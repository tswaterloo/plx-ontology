"""A deploy's warm switch never cuts an Ask answer (12-15 3:35 PM ET: two answers cut, their
stream and thread 404 on the new API). The process told to stop runs its answers to their end
(``server.Drain``); every API over the same state reads a run another live process owns from
its journal (``ask_runs.RemoteRun``): the reattach stream, the thread read and the chats list,
to the run's own answer, kept in the work log. A Stop or an answer to the run's question asked
on the other API reaches the owner. Two registries over one state directory stand for the two
processes (a mark's ``boot`` tells them apart; ``owner_alive`` the process)."""

from __future__ import annotations

import json
import threading
import time
import unittest
from pathlib import Path
import tempfile

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operator_api import ask_runs, models as m, server, work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.tests.test_ask_run_interrupted import _kill_owner
from operator_api.tests.test_ask_runs import SlowAskBackend, _parse_sse


class _Api:
    """Two API processes over one state directory: ``old`` started the run, ``new`` serves
    after the switch."""

    def __init__(self, test: unittest.TestCase, backend) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        backend.state_dir = self.root
        guard = PeopleExclusion(["11111111-2222-4333-8444-555555555555"])
        guard.attach_directory([])
        backend.work_log = wl.WorkLog(None, guard=lambda: guard)
        self.backend = backend
        self.test = test

    def client(self, user: str = "staff:demo") -> TestClient:
        app = create_app(self.backend, DevAuth(fixture_identity("plx", [user]), mode="mock"),
                         secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        self.test.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        return client

    def start_and_leave(self, client: TestClient, cid: str, question: str,
                        until: str = "Reading Soapbox shipments") -> None:
        seen = threading.Event()

        def go() -> None:
            with client.stream("POST", "/api/ask",
                               json={"question": question, "conversation_id": cid}) as resp:
                for line in resp.iter_lines():
                    if until in line:
                        seen.set()
                        break   # the reader was sent to the other API

        threading.Thread(target=go, daemon=True).start()
        self.test.assertTrue(seen.wait(5.0))

    def files(self, cid: str) -> list[str]:
        return sorted(p.name for p in (self.root / "ask-runs").rglob(f"{cid}*"))


class HandoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = SlowAskBackend()
        self.addCleanup(self.backend.release.set)
        self.api = _Api(self, self.backend)

    def test_a_run_under_way_on_the_old_api_is_read_on_the_new_one_to_its_answer(self) -> None:
        old = self.api.client()
        self.api.start_and_leave(old, "handover01", "Robertet invoices 2025")
        time.sleep(0.3)
        new = self.api.client()   # the switch: the reader is sent here

        wt = new.get("/api/work-log/threads/ask:handover01")
        self.assertEqual(wt.status_code, 200, wt.text)
        self.assertEqual(wt.json()["resume"]["active_run"]["steps"], ["Reading Soapbox shipments"])
        listed = {c["conversation_id"]: c for c in new.get("/api/ask/chats").json()["chats"]}
        self.assertTrue(listed["handover01"]["running"])

        got: dict = {}

        def reattach() -> None:
            with new.stream("GET", "/api/ask/runs/handover01/stream") as resp:
                got["status"] = resp.status_code
                got["elapsed"] = int(resp.headers.get(ask_runs.RUN_ELAPSED_HEADER, "-1"))
                got["text"] = "".join(resp.iter_text())

        reader = threading.Thread(target=reattach, daemon=True)
        reader.start()
        time.sleep(0.5)
        self.backend.release.set()   # the old API finishes the answer
        reader.join(10.0)
        self.assertFalse(reader.is_alive())
        self.assertEqual(got["status"], 200)
        self.assertGreaterEqual(got["elapsed"], 300)   # the run's own start, not the reattach
        events = _parse_sse(got["text"])
        names = [n for n, _ in events]
        self.assertEqual(names[0], "status")
        self.assertIn("token", names)
        self.assertEqual(names[-1], "answer")
        self.assertEqual(events[-1][1]["direct_answer"],
                         "Soapbox bottles split across air and boat.")
        self.assertNotIn("error", names)

        # the finished answer is kept where the new API serves it
        wt = new.get("/api/work-log/threads/ask:handover01").json()
        self.assertIsNone(wt["resume"]["active_run"])
        self.assertIsNone(wt["resume"]["interrupted_run"])
        self.assertEqual(len(wt["resume"]["turns"]), 1)
        self.assertEqual(wt["resume"]["turns"][0]["answer"]["direct_answer"],
                         "Soapbox bottles split across air and boat.")
        # its mark, journal and control files are gone
        for _ in range(50):
            if not self.api.files("handover01"):
                break
            time.sleep(0.05)
        self.assertEqual(self.api.files("handover01"), [])

    def test_stop_asked_on_the_new_api_stops_the_run_on_the_old(self) -> None:
        old = self.api.client()
        self.api.start_and_leave(old, "handstop01", "Robertet invoices 2025")
        new = self.api.client()
        got = new.post("/api/ask/runs/handstop01/stop")
        self.assertEqual(got.json(), {"stopped": True, "conversation_id": "handstop01"})
        self.assertTrue(self.backend.saw_cancel.wait(5.0))
        events = _parse_sse(new.get("/api/ask/runs/handstop01/stream").text)
        self.assertEqual(events[-1][0], "error")
        self.assertEqual((events[-1][1]["code"], events[-1][1]["reason"]),
                         ("stopped", "stopped"))

    def test_stop_naming_another_ask_leaves_the_followed_run_running(self) -> None:
        old = self.api.client()
        seen = threading.Event()

        def go() -> None:
            with old.stream("POST", "/api/ask", json={
                    "question": "Robertet invoices 2025", "conversation_id": "handkeep01",
                    "client_run": "client-run-A1"}) as resp:
                for line in resp.iter_lines():
                    if "Reading Soapbox shipments" in line:
                        seen.set()
                        break

        threading.Thread(target=go, daemon=True).start()
        self.assertTrue(seen.wait(5.0))
        new = self.api.client()
        other = new.post("/api/ask/runs/handkeep01/stop", params={"client_run": "client-run-B2"})
        self.assertEqual(other.json(), {"stopped": False, "conversation_id": "handkeep01"})
        self.assertFalse(self.backend.saw_cancel.wait(0.5))   # the followed run goes on
        own = new.post("/api/ask/runs/handkeep01/stop", params={"client_run": "client-run-A1"})
        self.assertTrue(own.json()["stopped"])
        self.assertTrue(self.backend.saw_cancel.wait(5.0))

    def test_the_old_api_gone_mid_run_ends_it_said_on_the_new(self) -> None:
        old = self.api.client()
        self.api.start_and_leave(old, "handgone01", "Robertet invoices 2025")
        new = self.api.client()
        got: dict = {}

        def reattach() -> None:
            with new.stream("GET", "/api/ask/runs/handgone01/stream") as resp:
                got["text"] = "".join(resp.iter_text())

        reader = threading.Thread(target=reattach, daemon=True)
        reader.start()
        time.sleep(0.4)
        _kill_owner(self.api.root / "ask-runs", "handgone01")   # SIGKILL past the drain
        reader.join(10.0)
        self.assertFalse(reader.is_alive())
        err = [d for n, d in _parse_sse(got["text"]) if n == "error"]
        self.assertEqual(len(err), 1, got["text"])
        self.assertEqual((err[0]["code"], err[0]["reason"]), ("stream_interrupted", "restart"))
        wt = new.get("/api/work-log/threads/ask:handgone01").json()
        self.assertEqual(wt["resume"]["interrupted_run"]["question"], "Robertet invoices 2025")

    def test_another_reader_never_reads_stops_or_answers_it(self) -> None:
        old = self.api.client()
        self.api.start_and_leave(old, "handpriv01", "Robertet invoices 2025")
        other = self.api.client("staff:other")
        self.assertEqual(other.get("/api/ask/runs/handpriv01/stream").status_code, 404)
        self.assertEqual(other.get("/api/work-log/threads/ask:handpriv01").status_code, 404)
        self.assertEqual(other.post("/api/ask/runs/handpriv01/stop").json()["stopped"], False)
        self.assertEqual(other.post("/api/ask/runs/handpriv01/answer",
                                    json={"question_id": "q1", "option": 0}).status_code, 404)
        self.assertNotIn("handpriv01", [c["conversation_id"] for c in
                                        other.get("/api/ask/chats").json()["chats"]])
        self.assertFalse(self.backend.saw_cancel.is_set())
        # a mark naming another reader, put in this reader's folder, is never followed for them
        mark = next((self.api.root / "ask-runs").rglob("handpriv01.json"))
        body = json.loads(mark.read_text())
        body["reader_key"] = "staff:other"
        mark.write_text(json.dumps(body))
        fresh = self.api.client()
        self.assertEqual(fresh.get("/api/ask/runs/handpriv01/stream").status_code, 404)

    def test_runs_followed_at_1_10_and_60_none_lost_or_doubled(self) -> None:
        root = self.api.root / "runs-n"
        for n in (1, 10, 60):
            with self.subTest(n=n):
                go = threading.Event()
                owner = ask_runs.AskRunRegistry(marks=ask_runs.RunMarks(root, boot=f"own{n}"),
                                                control_every=0.05)
                here = ask_runs.AskRunRegistry(marks=ask_runs.RunMarks(root, boot=f"new{n}"))

                def runner(run: ask_runs.AskRun) -> None:
                    run.emit("status", {"message": f"step of {run.conversation_id}"})
                    go.wait(10)
                    run.emit("answer", {"text": f"answer of {run.conversation_id}"})

                ids = [f"n{n:02d}x{i:03d}" for i in range(n)]
                for cid in ids:
                    owner.start("staff:demo", cid, f"q {cid}", runner)
                listed = here.active_for("staff:demo")
                self.assertEqual(sorted(r.conversation_id for r in listed), ids)
                self.assertTrue(all(isinstance(r, ask_runs.RemoteRun) for r in listed))
                begun = time.monotonic()
                go.set()
                frames = {}
                for cid in ids:
                    run = here.get("staff:demo", cid)
                    frames[cid] = "".join(run.subscribe(snapshot=True, every=0.1))
                took = time.monotonic() - begun
                for cid in ids:
                    answers = [d for e, d in _parse_sse(frames[cid]) if e == "answer"]
                    self.assertEqual(answers, [{"text": f"answer of {cid}"}], frames[cid])
                    self.assertEqual(frames[cid].count(f"step of {cid}"), 1)
                self.assertLess(took, 5.0)

    def test_a_garbled_journal_line_or_a_bad_mark_is_never_shown(self) -> None:
        root = self.api.root / "garbled"
        go = threading.Event()
        owner = ask_runs.AskRunRegistry(marks=ask_runs.RunMarks(root, boot="own"))
        here = ask_runs.AskRunRegistry(marks=ask_runs.RunMarks(root, boot="new"))

        def runner(run: ask_runs.AskRun) -> None:
            run.emit("status", {"message": "first"})
            go.wait(10)
            run.emit("answer", {"text": "done"})

        owner.start("staff:demo", "garbled01", "q", runner)
        journal = next(root.rglob("garbled01.*.frames"))
        with open(journal, "a", encoding="utf-8") as fh:
            fh.write('{"e": "status", "c": 7}\n{not json\n')
        with self.assertLogs("operator_api.ask_runs", "WARNING") as said:
            run = here.get("staff:demo", "garbled01")
            go.set()
            text = "".join(run.subscribe(snapshot=True, every=0.1))
        self.assertEqual([n for n, _ in _parse_sse(text)], ["status", "answer"])
        self.assertEqual(sum("ask_run_journal_line_unreadable" in line for line in said.output), 2)

        # a mark whose run id is not one (a path) is not followed
        mark = ask_runs.RunMarks(root, boot="own2")
        bad = ask_runs.AskRun("staff:demo", "badrunid01", "q")
        mark.started(bad)
        path = next(root.rglob("badrunid01.json"))
        body = json.loads(path.read_text())
        body["run_id"] = "../../../etc/passwd"
        path.write_text(json.dumps(body))
        self.assertIsNone(here.get("staff:demo", "badrunid01"))
        self.assertIsNone(here.get("staff:demo", "../../etc"))

    def test_an_answer_nobody_takes_is_busy_never_a_made_up_outcome(self) -> None:
        root = self.api.root / "untaken"
        run = ask_runs.AskRun("staff:demo", "untaken001", "q")
        ask_runs.RunMarks(root, boot="own").started(run)   # its process reads no controls
        here = ask_runs.RunMarks(root, boot="new")
        mark = here.live_elsewhere("staff:demo", "untaken001")
        remote = ask_runs.RemoteRun(mark, here)
        with self.assertRaises(TimeoutError):
            here.send_answer(remote, "q1", option=0, text=None, wait=0.3)
        left = [p.name for p in root.rglob("untaken001.*") if ".ask-" in p.name
                or ".said-" in p.name]
        self.assertEqual(left, [])   # the unanswered hand-over is taken back
        run.journal.close()


class PersonHandoverTests(unittest.TestCase):
    def test_the_answer_to_the_runs_question_asked_on_the_new_api_reaches_the_old(self) -> None:
        from operator_api.tests.test_ask_person import ASKED, PersonAskBackend
        backend = PersonAskBackend()
        api = _Api(self, backend)
        old = api.client()
        api.start_and_leave(old, "handask001", "Open orders for Croda?", until="ask_person")
        new = api.client()
        pending = [d for _, d in _parse_sse_until(new, "handask001", "ask_person")]
        self.assertEqual((pending[0]["state"], pending[0]["question"]),
                         ("pending", ASKED["question"]))
        got = new.post("/api/ask/runs/handask001/answer",
                       json={"question_id": pending[0]["question_id"], "option": 0})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["outcome"], "answered")
        events = _parse_sse(new.get("/api/ask/runs/handask001/stream").text)
        self.assertEqual(events[-1][0], "answer")
        self.assertEqual(events[-1][1]["direct_answer"], "Going on with Croda Inc (US).")


def _parse_sse_until(client: TestClient, cid: str, event: str) -> list[tuple[str, dict]]:
    """The reattach stream's ``event`` frames up to its first one (then the reader leaves,
    on a thread of its own: leaving waits for the stream's next keep-alive)."""
    out: list[tuple[str, dict]] = []
    seen = threading.Event()

    def read() -> None:
        with client.stream("GET", f"/api/ask/runs/{cid}/stream") as resp:
            name = None
            for line in resp.iter_lines():
                if line.startswith("event: "):
                    name = line[len("event: "):]
                elif line.startswith("data: ") and name == event:
                    out.append((name, json.loads(line[len("data: "):])))
                    seen.set()
                    return

    threading.Thread(target=read, daemon=True).start()
    seen.wait(10.0)
    return list(out)


class DrainTests(unittest.TestCase):
    def test_a_stopping_api_ends_when_its_answers_are_said_or_at_the_bound(self) -> None:
        class Run:
            def __init__(self) -> None:
                self.said = False

            def said_end(self) -> bool:
                return self.said

        class Runs:
            def __init__(self, runs) -> None:
                self.runs, self.cut = runs, 0

            def live(self):
                return list(self.runs)

            def interrupt_all(self):
                self.cut += 1

        now = [0.0]
        one, two = Run(), Run()
        runs = Runs([one, two])
        drain = server.Drain(runs, 1800, clock=lambda: now[0])
        self.assertFalse(drain.done())
        now[0] = 900.0
        one.said = True
        self.assertFalse(drain.done())   # one still answering
        two.said = True
        self.assertTrue(drain.done())    # every answer sent (and kept): it may end
        self.assertEqual(runs.cut, 0)

        stuck = Runs([Run()])
        drain = server.Drain(stuck, 1800, clock=lambda: now[0])
        now[0] = 1000.0
        self.assertFalse(drain.done())
        now[0] = 1000.0 + 1800
        self.assertTrue(drain.done())    # the bound: what is left ends "restart", said
        self.assertEqual(stuck.cut, 1)
        self.assertTrue(server.Drain(None, 5).done())

        # a rollback's cut: what is left ends "restart" now, whatever the bound
        cutting = Runs([Run()])
        drain = server.Drain(cutting, 1800, clock=lambda: now[0])
        self.assertFalse(drain.done())
        drain.cut()
        self.assertTrue(drain.done())
        self.assertEqual(cutting.cut, 1)

    def test_the_drain_is_read_from_the_unit_and_an_unreadable_one_is_said(self) -> None:
        self.assertEqual(server.drain_seconds({}), float(server.GRACE_SECONDS))
        self.assertEqual(server.drain_seconds({server.DRAIN_ENV: "1800"}), 1800.0)
        for bad in ("abc", "-5", "0", "inf"):
            with self.subTest(bad=bad), self.assertLogs("operator_api", "WARNING"):
                self.assertEqual(server.drain_seconds({server.DRAIN_ENV: bad}),
                                 float(server.GRACE_SECONDS))


if __name__ == "__main__":
    unittest.main()
