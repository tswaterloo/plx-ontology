"""Decoupled in-flight Ask runs: survive disconnect/reload, support live reattach and Stop,
and keep completed answers safe from post-pass repair failures."""

from __future__ import annotations

import json
import queue
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace
import unittest
import unittest.mock

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operator_api import ask_runs, models as m, work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.backend_ask import AskMixin
from operator_api.mock import MockBackend


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = [ln for ln in block.splitlines() if ln and not ln.startswith(":")]
        if not lines:
            continue
        parsed = dict(ln.split(": ", 1) for ln in lines if ": " in ln)
        if "event" in parsed and "data" in parsed:
            out.append((parsed["event"], json.loads(parsed["data"])))
    return out


class SlowAskBackend(MockBackend):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.saw_cancel = threading.Event()
        self.finished = threading.Event()

    def ask(self, reader, request: m.AskRequest):
        conv = request.conversation_id or "conv_slow"
        cancel = ask_runs.current_cancel()
        yield "status", m.StatusEvent(step="searching", message="Reading Soapbox shipments", elapsed_ms=10)
        self.started.set()
        deadline = time.monotonic() + 5.0
        while not self.release.is_set() and time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                self.saw_cancel.set()
                return
            time.sleep(0.02)
        if cancel is not None and cancel.is_set():
            self.saw_cancel.set()
            return
        yield "token", m.TokenEvent(text="Soapbox bottles split across air and boat.", whole=True)
        ans = m.AnswerPayload(
            answer_id=f"ans_{conv}",
            question=request.question,
            outcome="answered",
            direct_answer="Soapbox bottles split across air and boat.",
            hidden=m.Hidden(count=0, by_owner=[], message=None),
            freshness=m.Freshness(),
            conversation_id=conv,
            latency_ms=120,
        )
        yield "answer", ans
        self.finished.set()


class ManyStepsBackend(MockBackend):
    """A long run: ``first`` steps (one said twice in a row), a wait, then ``then`` more."""

    def __init__(self, first: int, then: int) -> None:
        super().__init__()
        self.first, self.then = first, then
        self.started = threading.Event()
        self.release = threading.Event()

    def ask(self, reader, request: m.AskRequest):
        conv = request.conversation_id or "conv_many"
        for i in range(1, self.first + 1):
            yield "status", m.StatusEvent(step="reading", message=f"Step {i} reading", elapsed_ms=i)
            if i == 1:   # the same words again keep their number
                yield "status", m.StatusEvent(step="reading", message="Step 1 reading", elapsed_ms=i)
        self.started.set()
        self.release.wait(5.0)
        for i in range(self.first + 1, self.first + self.then + 1):
            yield "status", m.StatusEvent(step="reading", message=f"Step {i} reading", elapsed_ms=i)
        yield "answer", m.AnswerPayload(
            answer_id=f"ans_{conv}", question=request.question, outcome="answered",
            direct_answer="Done.", hidden=m.Hidden(count=0, by_owner=[], message=None),
            freshness=m.Freshness(), conversation_id=conv, latency_ms=1)


class AskRunProgressTests(unittest.TestCase):
    """12-15 owner: "the timer keeps resetting"; the list dropped its first steps (kept 8)."""

    def test_every_step_is_kept_numbered_once_for_any_count(self):
        for n in (1, 10, 60):
            with self.subTest(steps=n):
                run = ask_runs.AskRun("staff:demo", "conv", "q")
                for i in range(1, n + 1):
                    run.emit("status", m.StatusEvent(step="reading", message=f"s{i}", elapsed_ms=i))
                    run.emit("status", m.StatusEvent(step="reading", message=f"s{i}", elapsed_ms=i))
                summary = run.active_summary()
                self.assertEqual(summary["steps"], [f"s{i}" for i in range(1, n + 1)])
                frames = []
                gen = run.subscribe(snapshot=True, every=0.01)
                run.emit("answer", {"direct_answer": "x"})
                for chunk in gen:
                    frames.append(chunk)
                statuses = [d for e, d in _parse_sse("".join(frames)) if e == "status"]
                self.assertEqual(len(statuses), 2 * n)       # every frame replayed, none cut
                self.assertEqual([d["ordinal"] for d in statuses],
                                 [i for i in range(1, n + 1) for _ in (0, 1)])

    def test_elapsed_counts_from_the_runs_own_start_and_stops_at_its_end(self):
        run = ask_runs.AskRun("staff:demo", "conv", "q")
        with unittest.mock.patch.object(ask_runs.time, "monotonic", return_value=run._started_mono + 93.4):
            self.assertEqual(run.elapsed_ms(), 93400)
        run.finished_at = run._started_mono + 120.0
        with unittest.mock.patch.object(ask_runs.time, "monotonic", return_value=run._started_mono + 500.0):
            self.assertEqual(run.elapsed_ms(), 120000)


class AskRunsHttpTests(unittest.TestCase):
    def _client(self, backend: MockBackend, user: str = "staff:demo") -> TestClient:
        if getattr(backend, "work_log", None) is None:
            guard = PeopleExclusion(["11111111-2222-4333-8444-555555555555"])
            guard.attach_directory([])
            backend.work_log = wl.WorkLog(None, guard=lambda: guard)
        app = create_app(backend, DevAuth(fixture_identity("plx", [user]), mode="mock"),
                         secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        r = client.post("/api/auth/dev-login", json={})
        self.assertEqual(r.status_code, 200)
        return client

    def test_a_scripts_ask_is_logged_but_not_listed_and_a_persons_own_is(self):
        backend = SlowAskBackend()
        backend.release.set()
        client = self._client(backend)
        for cid, header in (("scriptchat01", {wl.MACHINE_ASK_HEADER: "replay"}),
                            ("personchat01", {})):
            got = client.post("/api/ask", json={"question": f"q {cid}", "conversation_id": cid},
                              headers=header)
            self.assertEqual(got.status_code, 200, got.text)
            self.assertIn("answer", [n for n, _ in _parse_sse(got.text)])
        listed = [c["conversation_id"] for c in client.get("/api/ask/chats").json()["chats"]]
        self.assertEqual(listed, ["personchat01"])
        asked = client.get("/api/work-log", params={"kind": "ask"}).json()["events"]
        self.assertEqual(sorted(e["title"] for e in asked), ["q personchat01", "q scriptchat01"])

    def test_machine_ask_never_appears_in_chats_while_running_or_after_finishing(self):
        backend = SlowAskBackend()
        client = self._client(backend)
        cid = "qw-fu-123456"
        first_chunk = threading.Event()

        def run_machine() -> None:
            with client.stream(
                "POST",
                "/api/ask",
                json={"question": "Sotck on P-02082", "conversation_id": cid},
                headers={wl.MACHINE_ASK_HEADER: "1"},
            ) as resp:
                self.assertEqual(resp.status_code, 200)
                for line in resp.iter_lines():
                    if "Reading Soapbox shipments" in line:
                        first_chunk.set()

        t = threading.Thread(target=run_machine, daemon=True)
        t.start()
        self.assertTrue(first_chunk.wait(3.0))

        # While the machine ask is actively running, /api/ask/chats MUST NOT expose it!
        chats_running = client.get("/api/ask/chats").json()
        self.assertTrue(chats_running["available"])
        self.assertEqual(
            [c["conversation_id"] for c in chats_running["chats"] if c["conversation_id"] == cid],
            [],
        )

        # Finish the run and verify it STILL stays out of /api/ask/chats while remaining in work-log audit trail
        backend.release.set()
        t.join(3.0)
        self.assertTrue(backend.finished.wait(2.0))
        chats_after = client.get("/api/ask/chats").json()
        self.assertEqual(
            [c["conversation_id"] for c in chats_after["chats"] if c["conversation_id"] == cid],
            [],
        )
        asked = client.get("/api/work-log", params={"kind": "ask"}).json()["events"]
        self.assertIn("Sotck on P-02082", [e["title"] for e in asked])

    def test_in_flight_run_survives_disconnect_lists_running_and_reattaches(self):
        backend = SlowAskBackend()
        client = self._client(backend)
        cid = "soapbox1234"

        # Start Ask on a thread and disconnect once the first event arrives (simulating reload).
        first_chunk = threading.Event()
        got_header: list[str] = []

        def start_and_drop() -> None:
            with client.stream(
                "POST",
                "/api/ask",
                json={"question": "Soapbox shipments", "conversation_id": cid},
            ) as resp:
                self.assertEqual(resp.status_code, 200)
                got_header.append(resp.headers.get("x-plx-conversation-id") or "")
                for line in resp.iter_lines():
                    if "Reading Soapbox shipments" in line:
                        first_chunk.set()
                        break  # close stream early (client reload / tab close)

        t = threading.Thread(target=start_and_drop, daemon=True)
        t.start()
        self.assertTrue(first_chunk.wait(3.0))
        self.assertEqual(got_header, [cid])

        # Backend run is still alive: /api/ask/chats shows it with running=True.
        chats = client.get("/api/ask/chats").json()
        self.assertTrue(chats["available"])
        running = [c for c in chats["chats"] if c["conversation_id"] == cid]
        self.assertEqual(len(running), 1)
        self.assertTrue(running[0]["running"])

        # Another reader cannot stream or stop this reader's run.
        other = self._client(backend, user="staff:other")
        self.assertEqual(other.get(f"/api/ask/runs/{cid}/stream").status_code, 404)
        self.assertEqual(other.post(f"/api/ask/runs/{cid}/stop").json()["stopped"], False)

        # Reopening thread mid-stream returns 200 with active_run (not 404).
        wt = client.get(f"/api/work-log/threads/ask:{cid}")
        self.assertEqual(wt.status_code, 200, wt.text)
        active = wt.json()["resume"]["active_run"]
        self.assertIsNotNone(active)
        self.assertEqual(active["conversation_id"], cid)
        self.assertEqual(active["question"], "Soapbox shipments")
        self.assertIn("Reading Soapbox shipments", active["steps"])

        # Reattach to the live SSE stream, then let the backend finish.
        def release_soon() -> None:
            time.sleep(0.08)
            backend.release.set()

        threading.Thread(target=release_soon, daemon=True).start()
        reattached = client.get(f"/api/ask/runs/{cid}/stream")
        self.assertEqual(reattached.status_code, 200, reattached.text)
        evs = _parse_sse(reattached.text)
        names = [n for n, _ in evs]
        self.assertIn("status", names)
        self.assertIn("answer", names)
        answer_ev = next(d for n, d in evs if n == "answer")
        self.assertEqual(answer_ev["direct_answer"], "Soapbox bottles split across air and boat.")
        t.join(3.0)

        # Work log now holds the completed answer (written by the decoupled runner).
        self.assertTrue(backend.finished.wait(2.0))
        after = client.get(f"/api/work-log/threads/ask:{cid}").json()
        self.assertIsNone(after["resume"]["active_run"])
        self.assertEqual(len(after["resume"]["turns"]), 1)
        self.assertEqual(
            after["resume"]["turns"][0]["answer"]["direct_answer"],
            "Soapbox bottles split across air and boat.",
        )

    def test_a_long_run_reattached_resumes_with_every_step_and_its_own_clock(self):
        backend = ManyStepsBackend(first=12, then=3)
        client = self._client(backend)
        cid = "longrun1215"
        posted: list[int] = []

        def start_and_drop() -> None:
            with client.stream("POST", "/api/ask",
                               json={"question": "Long one", "conversation_id": cid}) as resp:
                posted.append(int(resp.headers[ask_runs.RUN_ELAPSED_HEADER]))
                for line in resp.iter_lines():
                    if "Step 12 reading" in line:
                        break   # the stream drops (reconnect, reload, tab closed)

        t = threading.Thread(target=start_and_drop, daemon=True)
        t.start()
        self.assertTrue(backend.started.wait(3.0))
        t.join(3.0)
        time.sleep(0.05)
        active = client.get(f"/api/work-log/threads/ask:{cid}").json()["resume"]["active_run"]
        self.assertEqual(active["steps"], [f"Step {i} reading" for i in range(1, 13)])

        backend.release.set()
        again = client.get(f"/api/ask/runs/{cid}/stream")
        self.assertEqual(again.status_code, 200, again.text)
        # the reattach says how long the run has gone, by the run's own start: never less
        # than the first response said, and at least the wait since
        elapsed = int(again.headers[ask_runs.RUN_ELAPSED_HEADER])
        self.assertGreaterEqual(elapsed, posted[0] + 50)
        statuses = [d for e, d in _parse_sse(again.text) if e == "status"]
        placed: dict[int, str] = {}
        for d in statuses:
            self.assertEqual(placed.setdefault(d["ordinal"], d["message"]), d["message"])
        self.assertEqual(placed, {i: f"Step {i} reading" for i in range(1, 16)})

    def test_explicit_stop_cancels_in_flight_run(self):
        backend = SlowAskBackend()
        client = self._client(backend)
        cid = "stopme9999"

        stream_result: list[str] = []

        def run_stream() -> None:
            resp = client.post(
                "/api/ask",
                json={"question": "Long query", "conversation_id": cid},
            )
            stream_result.append(resp.text)

        t = threading.Thread(target=run_stream, daemon=True)
        t.start()
        self.assertTrue(backend.started.wait(3.0))

        stop_resp = client.post(f"/api/ask/runs/{cid}/stop")
        self.assertEqual(stop_resp.status_code, 200)
        self.assertEqual(stop_resp.json(), {"stopped": True, "conversation_id": cid})
        self.assertTrue(backend.saw_cancel.wait(3.0))
        t.join(3.0)
        self.assertTrue(stream_result)
        evs = _parse_sse(stream_result[0])
        self.assertTrue(any(n == "error" and d.get("code") == "stopped" for n, d in evs))

    def test_a_run_that_ends_without_an_answer_says_so_and_a_reattach_replays_it(self):
        """12-09: an Ask stream closed with no answer and no error. A runner that returns
        nothing ends with one typed error (its run id, reason no_answer), the stream closes
        on it, and the reattach route replays the same error."""
        class Silent(MockBackend):
            def ask(self, reader, request):
                yield "status", m.StatusEvent(step="searching", message="Reading", elapsed_ms=1)

        client = self._client(Silent())
        got = client.post("/api/ask", json={"question": "q", "conversation_id": "silentrun01"})
        evs = _parse_sse(got.text)
        self.assertEqual([n for n, _ in evs], ["status", "error"])
        err = evs[-1][1]
        self.assertEqual((err["code"], err["reason"]), ("internal", "no_answer"))
        self.assertRegex(err["run_id"], r"^[0-9a-f]{24}$")
        self.assertIn(f"incident {err['run_id'][:12]}", err["message"])
        again = _parse_sse(client.get("/api/ask/runs/silentrun01/stream").text)
        self.assertEqual(again[-1], ("error", err))

    def test_a_stalled_run_ends_said_and_stopped_but_one_waiting_on_its_person_does_not(self):
        reg = ask_runs.AskRunRegistry(stall=60.0, watch_every=3600.0)
        gate = threading.Event()

        def runner(run):
            while not run.cancel.is_set() and not gate.is_set():
                time.sleep(0.01)

        stalled = reg.start("r1", "c_stall", "q", runner)
        waiting = reg.start("r1", "c_person", "q", runner)
        waiting.person = SimpleNamespace(pending=lambda: True)
        quiet = time.monotonic() + 61.0
        self.assertEqual(reg.check_stalls(now=quiet), [stalled])
        self.assertTrue(stalled.cancel.is_set())
        self.assertFalse(waiting.cancel.is_set())
        evs = _parse_sse("".join(stalled.subscribe(snapshot=True)))
        self.assertEqual(evs[-1][0], "error")
        self.assertEqual((evs[-1][1]["reason"], evs[-1][1]["run_id"]),
                         ("stalled", stalled.run_id))
        with self.assertRaises(ValueError):   # a reason the model does not name is refused
            waiting.end("internal", "slow")
        # progress (an event) restarts the clock: a run that keeps saying something is
        # never stalled, however long it runs
        waiting.person = None
        waiting.emit("status", m.StatusEvent(step="reading", message="r", elapsed_ms=1))
        self.assertEqual(reg.check_stalls(now=waiting.last_progress + 59.0), [])
        gate.set()

    def test_a_restart_ends_each_run_said_and_keeps_its_mark_for_the_next_process(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            marks = ask_runs.RunMarks(Path(tmp), boot="old")
            reg = ask_runs.AskRunRegistry(marks=marks, watch_every=3600.0)
            run = reg.start("r1", "c_restart", "Which POs are late?",
                            lambda r: r.cancel.wait(5.0))
            reader = run.subscribe()
            reg.closing(0.05)
            evs = _parse_sse("".join(reader))
            self.assertEqual(evs[-1][0], "error")
            self.assertEqual((evs[-1][1]["code"], evs[-1][1]["reason"]),
                             ("stream_interrupted", "restart"))
            deadline = time.monotonic() + 3.0
            while not run.done and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(run.done)
            # the next process (another boot; this one counted gone) says it was cut off
            nxt = ask_runs.RunMarks(Path(tmp), boot="new")
            with unittest.mock.patch.object(ask_runs, "owner_alive", return_value=False):
                self.assertEqual(nxt.interrupted("r1", "c_restart")["question"],
                                 "Which POs are late?")

    def test_keep_alives_sent_during_quiet_run(self):
        run = ask_runs.AskRun("reader1", "c_ka", "Slow query")

        def finish_later() -> None:
            time.sleep(0.28)
            run.publish("answer", SimpleNamespace(), "event: answer\ndata: {}\n\n")
            run.finish()

        threading.Thread(target=finish_later, daemon=True).start()
        chunks = list(run.subscribe(every=0.08))
        self.assertGreaterEqual(chunks.count(ask_runs.KEEP_ALIVE), 2)
        self.assertEqual(chunks[-1], "event: answer\ndata: {}\n\n")

    def test_drain_responds_promptly_to_external_cancel(self):
        class Dummy(AskMixin):
            pass

        events: "queue.Queue[tuple[str, object]]" = queue.Queue()
        fut: Future = Future()
        cancel = threading.Event()
        threading.Timer(0.15, cancel.set).start()
        started = time.monotonic()
        list(Dummy()._drain(events, fut, 60.0, cancel))
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertTrue(fut.cancelled())
