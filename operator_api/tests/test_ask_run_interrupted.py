"""An Ask run an API restart cut off is said on reload, never silently lost (pilot 12-04: a
staff member's first question vanished in a restart). The runs live in one process's memory;
``ask_runs.RunMarks`` marks each run under way on disk, and a mark another process left is
read back as "interrupted" with the question kept, for that reader only."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from pathlib import Path

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operator_api import ask_runs, models as m, work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.tests.test_ask_runs import SlowAskBackend, _parse_sse


def _gone_owner() -> dict:
    """The owner record of a process that has exited (a real pid, no longer running)."""
    done = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)
    return {"host_boot": ask_runs._host_boot(), "pid": int(done.stdout), "pid_started": "0"}


def _kill_owner(root: Path, cid: str) -> None:
    """What a restart does to a mark: its writing process is gone."""
    for path in root.rglob(f"{cid}.json"):
        got = json.loads(path.read_text())
        got["owner"] = _gone_owner()
        path.write_text(json.dumps(got))


class InterruptedRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = SlowAskBackend()
        self.backend.state_dir = Path(self.tmp.name)
        guard = PeopleExclusion(["11111111-2222-4333-8444-555555555555"])
        guard.attach_directory([])
        self.backend.work_log = wl.WorkLog(None, guard=lambda: guard)
        self.addCleanup(self.backend.release.set)

    def _client(self, user: str = "staff:demo") -> TestClient:
        """A fresh API process over the same state (a restart: a new run registry)."""
        app = create_app(self.backend, DevAuth(fixture_identity("plx", [user]), mode="mock"),
                         secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        return client

    def _start_and_leave(self, client: TestClient, cid: str, question: str) -> None:
        first = threading.Event()

        def go() -> None:
            with client.stream("POST", "/api/ask",
                               json={"question": question, "conversation_id": cid}) as resp:
                for line in resp.iter_lines():
                    if "Reading Soapbox shipments" in line:
                        first.set()
                        break

        threading.Thread(target=go, daemon=True).start()
        self.assertTrue(first.wait(3.0))

    def test_a_run_cut_off_by_a_restart_is_said_on_reload_with_its_question(self) -> None:
        before = self._client()
        self._start_and_leave(before, "restart0001", "Robertet invoices 2025")
        after = self._client()   # a second process over the same state (a warm switch)

        # the old process still runs it (warm switch / another worker): never "interrupted",
        # and the new one says it is under way (12-15: this read was a 404)
        wt = after.get("/api/work-log/threads/ask:restart0001")
        self.assertEqual(wt.status_code, 200, wt.text)
        self.assertEqual(wt.json()["resume"]["active_run"]["question"], "Robertet invoices 2025")
        self.assertIsNone(wt.json()["resume"]["interrupted_run"])
        listed = {c["conversation_id"]: c for c in after.get("/api/ask/chats").json()["chats"]}
        self.assertTrue(listed["restart0001"]["running"])

        _kill_owner(Path(self.tmp.name) / "ask-runs", "restart0001")   # the old process is gone
        # (the chats list is kept 15 s by the read cache: a fresh key reads it now; the run
        # followed from the old process ends within ``OWNER_CHECK_SECONDS``)
        for _ in range(60):
            wt = after.get("/api/work-log/threads/ask:restart0001")
            if wt.status_code == 200 and wt.json()["resume"]["active_run"] is None:
                break
            threading.Event().wait(0.1)
        self.assertEqual(wt.status_code, 200, wt.text)   # was 404: nothing to reload
        resume = wt.json()["resume"]
        self.assertIsNone(resume["active_run"])
        self.assertEqual(resume["interrupted_run"]["question"], "Robertet invoices 2025")
        self.assertFalse(resume["interrupted_run"]["still_running"])
        listed = {c["conversation_id"]: c for c in after.get("/api/ask/chats", params={"limit": 99}).json()["chats"]}
        self.assertTrue(listed["restart0001"]["interrupted"])
        self.assertFalse(listed["restart0001"]["running"])

        # nobody else reads it
        other = self._client("staff:other")
        self.assertEqual(other.get("/api/work-log/threads/ask:restart0001").status_code, 404)
        self.assertNotIn("restart0001",
                         [c["conversation_id"] for c in other.get("/api/ask/chats").json()["chats"]])

        # asked again in the new process: answered, and no longer said interrupted
        self.backend.release.set()
        again = after.post("/api/ask", json={"question": "Robertet invoices 2025",
                                             "conversation_id": "restart0001"})
        self.assertIn("answer", [n for n, _ in _parse_sse(again.text)])
        self.assertTrue(self.backend.finished.wait(3.0))
        wt = after.get("/api/work-log/threads/ask:restart0001").json()
        self.assertIsNone(wt["resume"]["interrupted_run"])
        self.assertEqual(len(wt["resume"]["turns"]), 1)
        listed = {c["conversation_id"]: c for c in after.get("/api/ask/chats").json()["chats"]}
        self.assertFalse(listed["restart0001"]["interrupted"])

    def test_a_chat_renamed_or_deleted_while_its_first_answer_runs_keeps_it(self) -> None:
        # 12-08 dev walk: renaming (or deleting) a chat right after asking answered "not found":
        # the list showed it from its run, but no event of it was logged yet
        client = self._client()
        self._start_and_leave(client, "rename0001", "Robertet invoices 2025")
        got = client.post("/api/ask/chats/rename0001", json={"name": "Robertet check"})
        self.assertEqual(got.status_code, 200, got.text)
        listed = {c["conversation_id"]: c for c in got.json()["chats"]}
        self.assertEqual((listed["rename0001"]["title"], listed["rename0001"]["named"],
                          listed["rename0001"]["running"]), ("Robertet check", True, True))
        # another reader can neither name nor see it
        other = self._client("staff:other")
        self.assertEqual(other.post("/api/ask/chats/rename0001", json={"name": "x"}).status_code,
                         404)
        # the answer lands: the name holds, after a reload too
        self.backend.release.set()
        self.assertTrue(self.backend.finished.wait(3.0))
        for _ in range(50):
            if client.get("/api/work-log/threads/ask:rename0001").status_code == 200:
                break
            threading.Event().wait(0.1)
        listed = {c["conversation_id"]: c for c in self._client().get(
            "/api/ask/chats", params={"limit": 98}).json()["chats"]}
        self.assertEqual((listed["rename0001"]["title"], listed["rename0001"]["named"]),
                         ("Robertet check", True))

    def test_a_chat_deleted_while_its_first_answer_runs_stays_deleted(self) -> None:
        client = self._client()
        self._start_and_leave(client, "delete0001", "Robertet invoices 2025")
        got = client.post("/api/ask/chats/delete0001", json={"deleted": True})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertNotIn("delete0001", [c["conversation_id"] for c in got.json()["chats"]])
        self.backend.release.set()
        listed = self._client().get("/api/ask/chats", params={"limit": 97}).json()["chats"]
        self.assertNotIn("delete0001", [c["conversation_id"] for c in listed])

    def test_a_run_that_ends_removes_its_mark_and_a_logged_answer_outranks_one(self) -> None:
        marks = ask_runs.RunMarks(Path(self.tmp.name) / "ask-runs", boot="old")
        run = ask_runs.AskRun("staff:demo", "endedrun01", "q")
        marks.started(run)
        marks.finished(run)
        self.assertEqual(list((Path(self.tmp.name) / "ask-runs").rglob("*.json")), [])

        # an earlier process's mark, but the answer was logged after it started: not interrupted
        self.backend.release.set()
        client = self._client()
        got = client.post("/api/ask", json={"question": "q", "conversation_id": "loggedrun1"})
        self.assertIn("answer", [n for n, _ in _parse_sse(got.text)])
        stale = ask_runs.AskRun("staff:demo", "loggedrun1", "q")
        stale.started_at = "2000-01-01T00:00:00Z"
        ask_runs.RunMarks(Path(self.tmp.name) / "ask-runs", boot="old",
                          owner=_gone_owner()).started(stale)
        wt = self._client().get("/api/work-log/threads/ask:loggedrun1").json()
        self.assertIsNone(wt["resume"]["interrupted_run"])

    def test_every_cut_off_run_is_listed_once_at_1_10_and_60(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(n=n):
                root = Path(self.tmp.name) / "ask-runs"
                for p in root.rglob("*.json"):
                    p.unlink()
                old = ask_runs.RunMarks(root, boot=f"old{n}", owner=_gone_owner())
                ids = [f"cut{n:02d}x{i:03d}" for i in range(n)]
                for cid in ids:
                    old.started(ask_runs.AskRun("staff:demo", cid, f"question {cid}"))
                chats = self._client().get("/api/ask/chats", params={"limit": 500}).json()["chats"]
                cut = [c["conversation_id"] for c in chats if c.get("interrupted")]
                self.assertEqual(sorted(cut), sorted(ids))

    def test_an_unknown_or_unreadable_mark_fails_closed(self) -> None:
        root = Path(self.tmp.name) / "ask-runs"
        marks = ask_runs.RunMarks(root, boot="now")
        self.assertIsNone(marks.interrupted("staff:demo", "../../etc"))
        folder = root / "x"
        folder.mkdir(parents=True)
        old = ask_runs.RunMarks(root, boot="old", owner=_gone_owner())
        old.started(ask_runs.AskRun("staff:demo", "garbled001", "q"))
        path = next(root.rglob("garbled001.json"))
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(marks.interrupted("staff:demo", "garbled001"))
        # a mark naming another reader under this reader's folder is never theirs
        old.started(ask_runs.AskRun("staff:demo", "spoofed001", "q"))
        spoof = next(root.rglob("spoofed001.json"))
        spoof.write_text(spoof.read_text().replace("staff:demo", "staff:other"), encoding="utf-8")
        self.assertIsNone(marks.interrupted("staff:demo", "spoofed001"))


class FileThenWaitBackend(SlowAskBackend):
    """Keeps a file, then works on until released or stopped."""

    def ask(self, reader, request: m.AskRequest):
        yield "status", m.StatusEvent(step="answering", message="Building the workbook", elapsed_ms=5)
        yield "documents", m.DocumentsEvent(documents=[m.AskDocument(
            name="customers.xlsx", kind="xlsx", size=2048,
            download_url="/api/ask/documents/demo/customers.xlsx")])
        yield from super().ask(reader, request)


class FailingBackend(SlowAskBackend):
    def ask(self, reader, request: m.AskRequest):
        yield "status", m.StatusEvent(step="searching", message="Reading Soapbox shipments", elapsed_ms=1)
        raise RuntimeError("the model process died")


class SilentBackend(SlowAskBackend):
    def ask(self, reader, request: m.AskRequest):
        yield "status", m.StatusEvent(step="searching", message="Reading Soapbox shipments", elapsed_ms=1)


class StoppedChatReopensTests(unittest.TestCase):
    """12-15 (reproduced live): a new chat stopped about a second in showed "Stopped." and
    Ask it again, then on a reload (or a second device) "This conversation couldn't be
    opened": a run that ended before its first answer left nothing in the work log, and the
    thread read answered 404. Every turn that ends without its answer is kept as it ended."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _backend(self, cls=SlowAskBackend):
        backend = cls()
        backend.state_dir = Path(self.tmp.name)
        guard = PeopleExclusion(["11111111-2222-4333-8444-555555555555"])
        guard.attach_directory([])
        backend.work_log = wl.WorkLog(None, guard=lambda: guard)
        self.addCleanup(backend.release.set)
        return backend

    def _client(self, backend, user: str = "staff:demo") -> TestClient:
        app = create_app(backend, DevAuth(fixture_identity("plx", [user]), mode="mock"),
                         secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        return client

    def _stop_when_started(self, client, backend, cid: str, question: str) -> None:
        got: list[str] = []
        t = threading.Thread(target=lambda: got.append(client.post(
            "/api/ask", json={"question": question, "conversation_id": cid}).text), daemon=True)
        t.start()
        self.assertTrue(backend.started.wait(3.0))
        self.assertTrue(client.post(f"/api/ask/runs/{cid}/stop").json()["stopped"])
        t.join(3.0)
        self.assertIn(("error", "stopped"), [(n, d.get("code")) for n, d in _parse_sse(got[0])])

    def _turns(self, backend, cid: str, user: str = "staff:demo"):
        # a fresh process (a reload after the run is gone, a second device): nothing in memory
        got = self._client(backend, user).get(f"/api/work-log/threads/ask:{cid}")
        self.assertEqual(got.status_code, 200, got.text)
        return got.json()["resume"]["turns"]

    def test_a_new_chat_stopped_before_its_first_answer_reopens_with_its_question(self) -> None:
        backend = self._backend()
        client = self._client(backend)
        self._stop_when_started(client, backend, "stopnew001", "What were our top 3 customers last month?")
        # the same process right after (the run is done, still in memory) and a fresh one
        for reader in (client, self._client(backend)):
            got = reader.get("/api/work-log/threads/ask:stopnew001")
            self.assertEqual(got.status_code, 200, got.text)
            turns = got.json()["resume"]["turns"]
            self.assertEqual([(t["question"], t["answer"], t["ended"]["reason"]) for t in turns],
                             [("What were our top 3 customers last month?", None, "stopped")])
            self.assertEqual(turns[0]["ended"]["steps"], ["Reading Soapbox shipments"])
        listed = {c["conversation_id"]: c for c in self._client(backend).get(
            "/api/ask/chats").json()["chats"]}
        self.assertEqual(listed["stopnew001"]["question"], "What were our top 3 customers last month?")
        # nobody else opens it or sees it listed
        other = self._client(backend, "staff:other")
        self.assertEqual(other.get("/api/work-log/threads/ask:stopnew001").status_code, 404)
        self.assertNotIn("stopnew001", [c["conversation_id"] for c in
                                        other.get("/api/ask/chats").json()["chats"]])
        # a stop is neither an answer nor a fault in how the Ask has been doing
        seen = backend.work_log.observed()
        self.assertEqual([(d["answered"], d["failed"]) for d in seen["days"]], [(0, 0)])
        self.assertEqual(seen["failures"], [])

    def test_a_follow_up_stopped_keeps_the_answer_before_it_in_order(self) -> None:
        backend = self._backend()
        client = self._client(backend)
        backend.release.set()
        first = client.post("/api/ask", json={"question": "Soapbox split?", "conversation_id": "stopfol001"})
        self.assertIn("answer", [n for n, _ in _parse_sse(first.text)])
        backend.release.clear()
        backend.started.clear()
        self._stop_when_started(client, backend, "stopfol001", "and by month?")
        turns = self._turns(backend, "stopfol001")
        self.assertEqual([(t["question"], t["answer"] is not None, (t.get("ended") or {}).get("reason"))
                          for t in turns],
                         [("Soapbox split?", True, None), ("and by month?", False, "stopped")])

    def test_a_follow_up_sent_over_a_running_one_lists_both_in_the_order_asked(self) -> None:
        backend = self._backend()
        client = self._client(backend)
        got: list[str] = []
        t = threading.Thread(target=lambda: got.append(client.post("/api/ask", json={
            "question": "first, stopped by the next", "conversation_id": "steer00001"}).text),
            daemon=True)
        t.start()
        self.assertTrue(backend.started.wait(3.0))
        nxt: list[str] = []
        t2 = threading.Thread(target=lambda: nxt.append(client.post("/api/ask", json={
            "question": "the follow-up", "conversation_id": "steer00001"}).text), daemon=True)
        t2.start()                # it stops the run under way ...
        self.assertTrue(backend.saw_cancel.wait(3.0))
        backend.release.set()     # ... then answers
        t2.join(5.0)
        self.assertIn("answer", [n for n, _ in _parse_sse(nxt[0])])
        t.join(3.0)
        for _ in range(100):
            turns = self._turns(backend, "steer00001")
            if len(turns) == 2:
                break
            time.sleep(0.03)
        self.assertEqual([(t["question"], (t.get("ended") or {}).get("reason")) for t in turns],
                         [("first, stopped by the next", "stopped"), ("the follow-up", None)])

    def test_a_run_stopped_while_making_a_file_reopens_with_the_file(self) -> None:
        backend = self._backend(FileThenWaitBackend)
        client = self._client(backend)
        self._stop_when_started(client, backend, "stopfile01", "make a workbook of top customers")
        turns = self._turns(backend, "stopfile01")
        self.assertEqual(turns[0]["ended"]["reason"], "stopped")
        self.assertEqual([d["name"] for d in turns[0]["ended"]["documents"]], ["customers.xlsx"])

    def test_a_chat_whose_only_turn_failed_reopens_with_what_the_person_was_told(self) -> None:
        for cls, cid in ((FailingBackend, "failonly01"), (SilentBackend, "silent0001")):
            with self.subTest(cls.__name__):
                backend = self._backend(cls)
                client = self._client(backend)
                said = [d for n, d in _parse_sse(client.post("/api/ask", json={
                    "question": "top customers", "conversation_id": cid}).text) if n == "error"]
                self.assertEqual(len(said), 1)
                turns = self._turns(backend, cid)
                self.assertEqual([(t["question"], t["answer"], t["ended"]["reason"]) for t in turns],
                                 [("top customers", None, "error")])
                if cls is FailingBackend:   # the words shown, incident and all
                    self.assertEqual(turns[0]["ended"]["message"], said[0]["message"])

    def test_a_run_cut_by_a_restart_reopens_said_once(self) -> None:
        backend = self._backend()
        client = self._client(backend)
        got: list[str] = []
        t = threading.Thread(target=lambda: got.append(client.post("/api/ask", json={
            "question": "late POs", "conversation_id": "cutdeploy1"}).text), daemon=True)
        t.start()
        self.assertTrue(backend.started.wait(3.0))
        client.app.state.ask_runs.interrupt_all()      # the deploy's SIGTERM path
        t.join(3.0)
        _kill_owner(Path(self.tmp.name) / "ask-runs", "cutdeploy1")
        for _ in range(100):
            got_thread = self._client(backend).get("/api/work-log/threads/ask:cutdeploy1").json()
            if got_thread["resume"]["turns"]:
                break
            time.sleep(0.03)
        resume = got_thread["resume"]
        # kept as the turn it was (cut by the restart), not said twice
        self.assertEqual([(x["question"], x["ended"]["reason"]) for x in resume["turns"]],
                         [("late POs", "restart")])
        self.assertIsNone(resume["interrupted_run"])

    def test_a_stop_that_reaches_the_api_before_its_ask_still_stops_it(self) -> None:
        # 12-15: Stop one second in could reach the API before the ask; no run was under way,
        # the stop did nothing and the run went on to answer
        backend = self._backend()
        client = self._client(backend)
        early = client.post("/api/ask/runs/early00001/stop", params={"client_run": "run-aaaa0001"})
        self.assertEqual(early.json()["stopped"], False)
        got = client.post("/api/ask", json={"question": "top 3 customers", "conversation_id": "early00001",
                                             "client_run": "run-aaaa0001"})
        self.assertIn(("error", "stopped"), [(n, d.get("code")) for n, d in _parse_sse(got.text)])
        turns = self._turns(backend, "early00001")
        self.assertEqual([(t["question"], t["ended"]["reason"]) for t in turns], [("top 3 customers", "stopped")])
        # another ask of the chat (its own id) is not stopped by it
        backend.release.set()
        again = client.post("/api/ask", json={"question": "and last week?", "conversation_id": "early00001",
                                               "client_run": "run-bbbb0002"})
        self.assertIn("answer", [n for n, _ in _parse_sse(again.text)])
        # an unknown or malformed id is refused, never kept
        self.assertEqual(client.post("/api/ask/runs/early00001/stop", params={"client_run": "x"}).status_code, 422)

    def test_every_stopped_chat_reopens_at_1_10_and_60(self) -> None:
        backend = self._backend()
        for n in (1, 10, 60):
            with self.subTest(n=n):
                client = self._client(backend)
                ids = [f"many{n:02d}x{i:03d}" for i in range(n)]
                for cid in ids:
                    # a turn kept as it ended, as ``_run_ask_events`` keeps it
                    who = SimpleNamespace(key="staff:demo", display_name="Demo", session=None)
                    wl.Notes(backend.work_log, lambda r: None, None).ask_stopped(
                        who, m.AskRequest(question=f"q {cid}", conversation_id=cid), "stopped",
                        asked_at=time.time())
                listed = {c["conversation_id"] for c in client.get(
                    "/api/ask/chats", params={"limit": 500}).json()["chats"]}
                self.assertTrue(set(ids) <= listed)
                for cid in ids:
                    self.assertEqual([t["question"] for t in self._turns(backend, cid)], [f"q {cid}"])


class OwnerAliveTests(unittest.TestCase):
    def test_a_mark_is_interrupted_only_when_its_process_is_gone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            me = ask_runs.RunMarks(root, boot="now")
            cases = (
                ("this process, another registry (warm switch, worker)", ask_runs.this_process(), False),
                ("an exited process", _gone_owner(), True),
                ("the same pid after a host reboot", {**ask_runs.this_process(), "host_boot": "other"}, True),
                ("a reused pid (started at another time)", {**ask_runs.this_process(), "pid_started": "1"}, True),
                ("no owner recorded (an older mark)", None, True),
            )
            for i, (label, owner, cut) in enumerate(cases):
                with self.subTest(label):
                    cid = f"owner{i:03d}"
                    run = ask_runs.AskRun("staff:demo", cid, "q")
                    ask_runs.RunMarks(root, boot="old", owner=owner or {}).started(run)
                    if owner is None:
                        path = next(root.rglob(f"{cid}.json"))
                        got = json.loads(path.read_text()); got.pop("owner")
                        path.write_text(json.dumps(got))
                    self.assertEqual(me.interrupted("staff:demo", cid) is not None, cut)


if __name__ == "__main__":
    unittest.main()
