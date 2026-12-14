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
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operator_api import ask_runs, work_log as wl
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

        # the old process still runs it (warm switch / another worker): never "interrupted"
        wt = after.get("/api/work-log/threads/ask:restart0001")
        self.assertEqual(wt.status_code, 404, wt.text)
        listed = {c["conversation_id"]: c for c in after.get("/api/ask/chats").json()["chats"]}
        self.assertNotIn("restart0001", listed)

        _kill_owner(Path(self.tmp.name) / "ask-runs", "restart0001")   # the old process is gone
        # (the chats list is kept 15 s by the read cache: a fresh key reads it now)
        wt = after.get("/api/work-log/threads/ask:restart0001")
        self.assertEqual(wt.status_code, 200, wt.text)   # was 404: nothing to reload
        resume = wt.json()["resume"]
        self.assertIsNone(resume["active_run"])
        self.assertEqual(resume["interrupted_run"]["question"], "Robertet invoices 2025")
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
