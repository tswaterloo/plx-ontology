"""Fast shutdown of long-lived ``GET /api/events`` SSE streams on SIGTERM / server stop.

During a deploy (``plx-release restart``), uvicorn waits up to ``GRACE_SECONDS`` (180 s)
for active requests to drain so in-flight Ask answers finish cleanly (ARCH-T6). Long-lived
``/api/events`` SSE connections must exit immediately when shutdown is signaled so they do
not hold ``plx-api`` open for the entire 180-second grace period.
"""

from __future__ import annotations

import asyncio
import http.client
import socket
import threading
import time
import unittest

import uvicorn
from fastapi.testclient import TestClient

from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.events import EventCenter
from operator_api.mock import MockBackend
from operator_api.server import GRACE_SECONDS, _make_server


class _Backend(MockBackend):
    def events_mark(self):
        return "cycle-1"


class EventCenterShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_wakes_waiting_subscriber_and_cancels_watcher_promptly(self):
        center = EventCenter(_Backend(), every=30.0)
        q = center.subscribe("person-a")
        task = center._task
        self.assertIsNotNone(task)

        started = time.monotonic()
        center.shutdown()
        item = await asyncio.wait_for(q.get(), timeout=0.5)
        elapsed = time.monotonic() - started

        self.assertTrue(center.stopping)
        self.assertTrue(center.is_stop(item))
        self.assertLess(elapsed, 0.5)
        await asyncio.sleep(0.02)
        self.assertTrue(task.done())
        center.unsubscribe(q)

    async def test_shutdown_wakes_full_subscriber_queue(self):
        center = EventCenter(_Backend(), every=30.0, queue_size=1)
        q = center.subscribe("person-a")
        center.publish_mine("person-a")
        self.assertTrue(q.full())

        center.shutdown()
        item = await asyncio.wait_for(q.get(), timeout=0.5)
        self.assertTrue(center.is_stop(item))
        center.unsubscribe(q)

    async def test_subscribe_after_shutdown_returns_stop_sentinel_without_watcher(self):
        center = EventCenter(_Backend(), every=30.0)
        center.shutdown()
        q = center.subscribe("person-a")
        self.assertIsNone(center._task)
        self.assertTrue(center.is_stop(q.get_nowait()))


class RouteAndServerShutdownTests(unittest.TestCase):
    def _make_app(self):
        return create_app(
            _Backend(),
            DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
            secure_cookie=False,
        )

    def test_cross_thread_shutdown_ends_active_events_stream_under_one_second(self):
        app = self._make_app()
        client = TestClient(app, base_url="http://testserver")
        assert client.post("/api/auth/dev-login", json={}).status_code == 200

        got_release = threading.Event()
        shutdown_at: list[float] = []

        def trigger_shutdown() -> None:
            if got_release.wait(timeout=3.0):
                shutdown_at.append(time.monotonic())
                app.state.event_center.shutdown()

        trigger = threading.Thread(target=trigger_shutdown, daemon=True)
        trigger.start()

        lines: list[str] = []
        with client.stream("GET", "/api/events") as response:
            self.assertEqual(response.status_code, 200)
            for line in response.iter_lines():
                lines.append(line)
                if line == "event: release":
                    got_release.set()

        ended = time.monotonic()
        trigger.join(timeout=1.0)
        self.assertTrue(shutdown_at, "shutdown was never triggered")
        self.assertIn("event: release", lines)
        self.assertLess(ended - shutdown_at[0], 1.0)

    def test_uvicorn_server_exits_promptly_with_open_events_sse_client(self):
        app = self._make_app()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
            timeout_graceful_shutdown=GRACE_SECONDS,
        )
        server = _make_server(config)
        thread = threading.Thread(target=server.run, name="test-uvicorn", daemon=True)
        thread.start()

        deadline = time.monotonic() + 5.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(server.started, "uvicorn failed to start")

        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/auth/dev-login", body="{}", headers={"Content-Type": "application/json"})
            login = conn.getresponse()
            login.read()
            self.assertEqual(login.status, 200)
            cookie = login.getheader("set-cookie").split(";", 1)[0]

            conn.request("GET", "/api/events", headers={"Cookie": cookie})
            sse_resp = conn.getresponse()
            self.assertEqual(sse_resp.status, 200)

            # Read the initial release event so we know the SSE generator is actively waiting.
            first_line = sse_resp.readline().decode("utf-8", errors="replace").strip()
            self.assertEqual(first_line, "event: release")
            _data_line = sse_resp.readline()
            _blank_line = sse_resp.readline()

            # Signal graceful shutdown (same as SIGTERM handler) and verify uvicorn exits fast.
            started = time.monotonic()
            server.should_exit = True
            rest = sse_resp.read()
            thread.join(timeout=3.0)
            elapsed = time.monotonic() - started

            self.assertFalse(thread.is_alive(), "uvicorn hung waiting for /api/events to close")
            self.assertLess(elapsed, 2.0)
            self.assertIsNotNone(rest)
            conn.close()
        finally:
            app.state.event_center.shutdown()
            server.should_exit = True
            thread.join(timeout=3.0)

    def test_an_ask_still_running_at_the_end_of_the_grace_is_told_the_restart_cut_it(self):
        """12-09: a deploy's stop cut an Ask stream at the end of the grace with no answer
        and no error. Just before the grace ends the run is ended said: an ``error`` with
        code stream_interrupted (the app looks for the answer in the work log), reason
        restart and the run's id; then the server exits."""
        import json
        from unittest import mock
        from operator_api import ask_runs, models as m, server as srv

        class Endless(_Backend):
            def ask(self, reader, request):
                yield "status", m.StatusEvent(step="reading", message="Reading", elapsed_ms=1)
                cancel = ask_runs.current_cancel()
                while cancel is not None and not cancel.wait(0.05):
                    pass

        app = create_app(Endless(), DevAuth(fixture_identity("plx", ["staff:demo"]),
                                            mode="mock"), secure_cookie=False)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with mock.patch.object(srv, "GRACE_SECONDS", 2.0), \
                mock.patch.object(srv, "ASK_CUT_MARGIN_SECONDS", 1.0):
            server = _make_server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                                 log_level="error", access_log=False,
                                                 timeout_graceful_shutdown=2.0))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 5.0
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/api/auth/dev-login", body="{}",
                         headers={"Content-Type": "application/json"})
            login = conn.getresponse()
            login.read()
            cookie = login.getheader("set-cookie").split(";", 1)[0]
            conn.request("POST", "/api/ask", body=json.dumps({"question": "q"}),
                         headers={"Content-Type": "application/json", "Cookie": cookie})
            resp = conn.getresponse()
            self.assertEqual(resp.readline().decode().strip(), "event: status")
            server.should_exit = True
            body = resp.read().decode()
            thread.join(5.0)
        self.assertFalse(thread.is_alive())
        frames = [b for b in body.split("\n\n") if b.startswith("event: error")]
        self.assertEqual(len(frames), 1, body)
        err = json.loads(frames[0].split("data: ", 1)[1])
        self.assertEqual((err["code"], err["reason"]), ("stream_interrupted", "restart"))
        self.assertTrue(err["run_id"])

    def test_an_ask_under_way_at_a_stop_runs_to_its_answer_within_the_drain(self):
        """12-15 3:35 PM ET: a deploy's stop cut two answers under way (180 s grace, then
        "restart"). The stopping API now lets an answer run to its end within the drain
        (``PLX_API_DRAIN_SECONDS``): its reader gets the answer, no error, and the server
        exits once it is sent."""
        import json
        import os
        from unittest import mock
        from operator_api import models as m

        finish = threading.Event()

        class Long(_Backend):
            def ask(self, reader, request):
                yield "status", m.StatusEvent(step="reading", message="Reading", elapsed_ms=1)
                finish.wait(10)
                yield "answer", m.AnswerPayload(
                    answer_id="ans_drain", question=request.question, outcome="answered",
                    direct_answer="Done after the stop.", hidden=m.Hidden(count=0),
                    freshness=m.Freshness(), conversation_id=request.conversation_id or "x",
                    latency_ms=5)

        app = create_app(Long(), DevAuth(fixture_identity("plx", ["staff:demo"]),
                                         mode="mock"), secure_cookie=False)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with mock.patch.dict(os.environ, {"PLX_API_DRAIN_SECONDS": "30"}):
            from operator_api import server as srv
            server = _make_server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                                 log_level="error", access_log=False,
                                                 timeout_graceful_shutdown=srv.drain_seconds()))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 5.0
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            conn.request("POST", "/api/auth/dev-login", body="{}",
                         headers={"Content-Type": "application/json"})
            login = conn.getresponse()
            login.read()
            cookie = login.getheader("set-cookie").split(";", 1)[0]
            conn.request("POST", "/api/ask", body=json.dumps({"question": "q"}),
                         headers={"Content-Type": "application/json", "Cookie": cookie})
            resp = conn.getresponse()
            self.assertEqual(resp.readline().decode().strip(), "event: status")
            server.should_exit = True          # the deploy's SIGTERM
            time.sleep(2.0)                    # past the old cut's share of this drain
            self.assertTrue(thread.is_alive())
            # the port no longer takes a connection: the other API takes the next request
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
            finish.set()
            body = resp.read().decode()
            thread.join(5.0)
        self.assertFalse(thread.is_alive())
        names = [b.split("\n", 1)[0] for b in body.split("\n\n") if b.startswith("event:")]
        self.assertEqual(names[-1], "event: answer", body)
        self.assertNotIn("event: error", names)
        self.assertEqual(app.state.ask_runs.live(), [])

    def test_a_rollbacks_cut_ends_the_drain_at_once_and_says_the_answer_was_cut(self):
        """12-16 review: a rollback must not wait on a drain. The drain-cut signal on a
        stopping API ends it at once: the answer under way ends "restart" (said to its reader)
        and the server exits; sent to an API still serving it changes nothing until its stop."""
        import json
        import os
        from unittest import mock
        from operator_api import models as m, server as srv

        class Endless(_Backend):
            def ask(self, reader, request):
                yield "status", m.StatusEvent(step="reading", message="Reading", elapsed_ms=1)
                from operator_api import ask_runs
                cancel = ask_runs.current_cancel()
                while cancel is not None and not cancel.wait(0.05):
                    pass

        app = create_app(Endless(), DevAuth(fixture_identity("plx", ["staff:demo"]),
                                            mode="mock"), secure_cookie=False)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with mock.patch.dict(os.environ, {"PLX_API_DRAIN_SECONDS": "600"}):
            server = _make_server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                                 log_level="error", access_log=False,
                                                 timeout_graceful_shutdown=srv.drain_seconds()))
            drain = srv.Drain(app.state.ask_runs, srv.drain_seconds())
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 5.0
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            conn.request("POST", "/api/auth/dev-login", body="{}",
                         headers={"Content-Type": "application/json"})
            login = conn.getresponse()
            login.read()
            cookie = login.getheader("set-cookie").split(";", 1)[0]
            conn.request("POST", "/api/ask", body=json.dumps({"question": "q"}),
                         headers={"Content-Type": "application/json", "Cookie": cookie})
            resp = conn.getresponse()
            self.assertEqual(resp.readline().decode().strip(), "event: status")
            # the rollback's signal reaches the serving API first: it keeps serving
            srv.cut_drain(server, drain)
            time.sleep(0.5)
            self.assertTrue(drain.urgent)
            self.assertFalse(drain.was_cut)
            self.assertEqual(len(app.state.ask_runs.live()), 1)
            server.should_exit = True          # the stop
            t0 = time.monotonic()
            srv.cut_drain(server, drain)        # as the SIGTERM handler does once urgent
            body = resp.read().decode()
            thread.join(10.0)
            took = time.monotonic() - t0
        self.assertFalse(thread.is_alive())
        self.assertLess(took, 10.0)            # never the 600 s drain
        self.assertTrue(drain.done())
        frames = [b for b in body.split("\n\n") if b.startswith("event: error")]
        self.assertEqual(len(frames), 1, body)
        err = json.loads(frames[0].split("data: ", 1)[1])
        self.assertEqual((err["code"], err["reason"]), ("stream_interrupted", "restart"))


if __name__ == "__main__":
    unittest.main()
