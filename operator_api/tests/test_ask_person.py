"""The Ask asks the person back (``operator_api.ask_person``): the session's
``plx.ask_person`` pauses the run, the question reaches the app on the run's stream (and
again on a reattach after a reload), the person's pick or own words come back through
``POST /api/ask/runs/{id}/answer`` as the tool's result and the same session goes on.
Where nobody is there to answer nothing ever waits. Injected sessions and the mock backend
only (isolated-fixture): no model is called."""
from __future__ import annotations

import json
import queue
import threading
import time
from types import SimpleNamespace
import unittest

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operating.agent_session import AgentRun
from operator_api import ask_person as ap
from operator_api import ask_answer_cache, ask_runs, autopilot_context, models as m
from operator_api import simple_ask as sa, work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend

ASKED = {"question": "Which Croda account do you mean?",
         "options": [{"label": "Croda Inc (US)", "description": "The US buyer, billed in USD"},
                     "Croda Canada"]}


def sse(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = [ln for ln in block.splitlines() if ln and not ln.startswith(":")]
        parsed = dict(ln.split(": ", 1) for ln in lines if ": " in ln)
        if "event" in parsed and "data" in parsed:
            out.append((parsed["event"], json.loads(parsed["data"])))
    return out


class Session:
    """A Claude Code session stand-in: its turn calls the bound ``plx.ask_person`` the way
    the gate does (in a thread of its own), then writes on from the tool's result."""

    def __init__(self, arguments=ASKED, write=lambda got: f"Going on with {got.get('answer')}.",
                 end_before_answer: bool = False) -> None:
        self.local_tools: dict = {}
        self.arguments, self.write, self.end_before_answer = arguments, write, end_before_answer
        self.result: dict = {}
        self.returned = threading.Event()

    def run(self, prompt, host):
        tool = self.local_tools[ap.NAME]
        caller = threading.Thread(target=lambda: self.result.update(tool.call(self.arguments)),
                                  daemon=True)
        caller.start()
        if self.end_before_answer:
            # the process ended (its ceiling, a crash) with the call still open
            time.sleep(0.2)
            self.returned.set()
            return AgentRun(events=[], final_text="", usage={"subtype": "timeout"})
        caller.join(10)
        self.returned.set()
        halt = getattr(self, "cancel_event", None)
        if halt is not None and halt.is_set():
            # the session's stop fired on the tool's result line: Claude Code is ended there
            return AgentRun(events=[], final_text="", usage={"subtype": "stopped"})
        call = {"type": "tool_call", "name": ap.NAME, "is_error": False,
                "arguments": dict(self.arguments), "result": dict(self.result)}
        return AgentRun(events=[call], final_text=self.write(self.result),
                        usage={"subtype": "success"})


def run_with(session: Session, line, cancel=None, question="Open orders for Croda?"):
    asker = SimpleNamespace(_host_for=lambda s: SimpleNamespace(close=lambda: None),
                            _agent_for=lambda on: session)
    return sa.run(asker, object(), question, [], cancel=cancel, tools=[ap.tool()],
                  person=line, cache=None)


class RoundTripTest(unittest.TestCase):
    def line(self, cancel=None):
        shown: "queue.Queue[dict]" = queue.Queue()
        return ap.PersonLine(shown.put, cancel), shown

    def test_the_run_pauses_until_the_person_picks_then_goes_on_from_the_pick(self):
        line, shown = self.line()
        session = Session()
        got: list = []
        runner = threading.Thread(target=lambda: got.append(run_with(session, line)), daemon=True)
        runner.start()
        first = shown.get(timeout=10)
        self.assertEqual(first["state"], "pending")
        self.assertEqual(first["question"], ASKED["question"])
        self.assertEqual(first["options"], [
            {"label": "Croda Inc (US)", "description": "The US buyer, billed in USD"},
            {"label": "Croda Canada", "description": None}])
        self.assertTrue(first["allow_other"])
        # paused: the session has not gone on while nobody answered
        time.sleep(0.3)
        self.assertFalse(session.returned.is_set())
        self.assertEqual(line.answer(first["question_id"], option=1), "answered")
        runner.join(10)
        ran = got[0]
        self.assertEqual(session.result, {"answered": True, "answer": "Croda Canada",
                                          "option": "Croda Canada"})
        self.assertEqual(ran.text, "Going on with Croda Canada.")
        self.assertIsNone(ran.clarify)
        self.assertEqual([(a["state"], a["answer"]) for a in ran.asked],
                         [("answered", "Croda Canada")])
        after = shown.get(timeout=2)
        self.assertEqual((after["state"], after["answer"]), ("answered", "Croda Canada"))
        # the answer shows what was asked and picked; it is never served from the cache
        payload = sa.answer_payload(ran, "Open orders for Croda?", "c1", 5, "a1")
        self.assertEqual([(a.question, a.answer) for a in payload.asked],
                         [(ASKED["question"], "Croda Canada")])
        self.assertEqual(payload.outcome, "answered")
        self.assertEqual(ask_answer_cache.extract_sources(ran), (None, "asked_person"))
        # a second answer to the same question is refused, not applied
        self.assertEqual(line.answer(first["question_id"], option=0), "not_pending")

    def test_own_words_are_the_result_and_their_figures_are_the_persons(self):
        line, shown = self.line()
        session = Session(write=lambda got: f"Taking {got['answer']}.")
        got: list = []
        runner = threading.Thread(target=lambda: got.append(run_with(session, line)), daemon=True)
        runner.start()
        qid = shown.get(timeout=10)["question_id"]
        self.assertEqual(line.answer(qid, text="   "), "empty")
        self.assertEqual(line.answer(qid, option=7), "bad_option")
        self.assertEqual(line.answer("nope", option=0), "unknown")
        self.assertEqual(line.answer(qid, text="  the account   ending 4471 "), "answered")
        runner.join(10)
        self.assertEqual(session.result, {"answered": True,
                                          "answer": "the account ending 4471"})
        self.assertEqual(got[0].text, "Taking the account ending 4471.")
        # 4471 is the person's own words, as a figure in their question is: not untraced
        # (the same words with no such answer are)
        self.assertEqual(got[0].unverified, [])
        self.assertTrue(sa.ask_refs.render("Taking the account ending 4471.", [],
                                           ["Open orders for Croda?"]).untraced)

    def test_a_question_without_room_for_own_words_takes_only_its_options(self):
        line, shown = self.line()
        session = Session(arguments={**ASKED, "allow_other": False})
        threading.Thread(target=lambda: run_with(session, line), daemon=True).start()
        first = shown.get(timeout=10)
        self.assertFalse(first["allow_other"])
        self.assertEqual(line.answer(first["question_id"], text="neither"), "no_other")
        self.assertEqual(line.answer(first["question_id"], option=0), "answered")
        self.assertTrue(session.returned.wait(10))

    def test_stop_ends_the_wait(self):
        cancel = threading.Event()
        line, shown = self.line(cancel)
        session = Session(write=lambda got: "")
        got = []
        runner = threading.Thread(target=lambda: got.append(run_with(session, line, cancel=cancel)),
                                  daemon=True)
        runner.start()
        shown.get(timeout=10)
        cancel.set()
        self.assertTrue(session.returned.wait(5))
        runner.join(5)
        self.assertEqual(session.result, {"answered": False, "why": "stopped"})
        self.assertIsNone(got[0].clarify)
        self.assertFalse(got[0].text.strip())

    def test_a_question_the_sessions_end_cut_off_is_asked_back_never_lost(self):
        line, shown = self.line()
        session = Session(end_before_answer=True)
        ran = run_with(session, line)
        shown.get(timeout=5)
        self.assertEqual(ran.clarify, {"question": ASKED["question"],
                                       "options": ["Croda Inc (US)", "Croda Canada"]})
        self.assertIn("ended before your answer", ran.text)
        self.assertTrue(ran.stopped)
        payload = sa.answer_payload(ran, "Open orders for Croda?", "c1", 5, "a1")
        self.assertEqual(payload.outcome, "abstained")
        self.assertEqual([o.label for o in payload.clarify.options],
                         ["Croda Inc (US)", "Croda Canada"])
        # the waiting call was released by the session's end, not left hanging
        for _ in range(50):
            if session.result:
                break
            time.sleep(0.05)
        self.assertEqual(session.result, {"answered": False, "why": "ended"})


    def test_a_question_left_unanswered_ends_the_run_and_stays_answerable(self):
        run_cancel = threading.Event()
        shown: "queue.Queue[dict]" = queue.Queue()
        line = ap.PersonLine(shown.put, run_cancel, idle=0.3)
        session = Session()
        started = time.monotonic()
        ran = run_with(session, line, cancel=run_cancel)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(session.result, {"answered": False, "why": "idle"})
        # the session was stopped (its process freed); the run itself was not: it answers
        self.assertTrue(line.idled)
        self.assertFalse(run_cancel.is_set())
        self.assertEqual(ran.clarify, {"question": ASKED["question"],
                                       "options": ["Croda Inc (US)", "Croda Canada"]})
        self.assertIn("no answer came", ran.text)
        self.assertIsNone(ran.failure)
        payload = sa.answer_payload(ran, "Open orders for Croda?", "c1", 5, "a1")
        self.assertEqual(payload.outcome, "abstained")
        self.assertEqual(payload.clarify.question, ASKED["question"])

    def test_an_unanswered_question_does_not_mask_a_provider_failure(self):
        class FailedSession(Session):
            def run(self, prompt, host):
                super().run(prompt, host)
                return AgentRun(events=[], final_text="Provider diagnostic.",
                                usage={"is_error": True, "subtype": "success"})

        line, shown = self.line()
        ran = run_with(FailedSession(end_before_answer=True), line)
        self.assertEqual(shown.get(timeout=5)["state"], "pending")
        self.assertEqual((ran.failure, ran.agent_text), ("error", ""))
        payload = sa.answer_payload(ran, "q", "c1", 5, "a1")
        self.assertEqual(payload.assistant_unavailable, "error")
        self.assertNotIn("Provider diagnostic", payload.direct_answer)

    def test_the_idle_wait_is_read_from_the_environment(self):
        self.assertEqual(ap.idle_seconds({}), 1800.0)
        self.assertEqual(ap.idle_seconds({ap.IDLE_ENV: "90"}), 90.0)
        for bad in ("0", "-5", "soon", "inf"):
            with self.subTest(bad=bad):
                self.assertEqual(ap.idle_seconds({ap.IDLE_ENV: bad}), 1800.0)


class NobodyThereTest(unittest.TestCase):
    def test_a_turn_with_no_person_attached_is_answered_at_once(self):
        tool = ap.tool()
        started = time.monotonic()
        self.assertEqual(tool.call(ASKED), ap.NO_PERSON)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_a_malformed_question_fails_closed_and_says_why(self):
        line = ap.PersonLine(lambda shown: self.fail("nothing is shown"))
        holder = SimpleNamespace(local_tools={ap.NAME: ap.tool()})
        bad = [{"question": "Which?", "options": ["only one"]},
               {"question": "Which?", "options": ["a", "b", "c", "d", "e"]},
               {"question": "Which?", "options": ["same", "same"]},
               {"question": "", "options": ["a", "b"]},
               {"question": "Which?", "options": ["a", "b"], "allow_other": "yes"},
               {"question": "Which?", "options": ["a", {"label": "b", "colour": "red"}]},
               {"question": "Which?", "options": ["a", "b"], "urgent": True},
               {"question": "x" * (ap.MAX_QUESTION + 1), "options": ["a", "b"]},   # the abuse guard (3d7396ee12)
               "Which?"]
        with ap.attached(holder, line):
            for arguments in bad:
                with self.subTest(arguments=arguments):
                    got = holder.local_tools[ap.NAME].call(arguments)
                    self.assertEqual((got["answered"], got["why"]),
                                     (False, "invalid_question"))
                    self.assertTrue(got["detail"])
        self.assertEqual(line.asks(), [])

    def test_a_reference_in_the_question_is_printed_from_the_sessions_results(self):
        rid = "sql://0123456789abcdef0123"
        seen = [{"type": "tool_call", "name": "plx.sql", "is_error": False,
                 "arguments": {"sql": "SELECT 1"},
                 "result": {"result": rid, "columns": ["account", "currency"],
                            "rows": [{"cite": f"{rid}#row=0", "cells": ["Croda Canada", "CAD"]},
                                     {"cite": f"{rid}#row=1", "cells": ["Croda Inc", "USD"]}]}}]
        shown: list = []
        line = ap.PersonLine(shown.append)
        holder = SimpleNamespace(local_tools={ap.NAME: ap.tool()})
        tool = holder.local_tools[ap.NAME]
        self.assertTrue(tool.sees_results)
        with ap.attached(holder, line):
            refused = tool.call({"question": "Which account?",
                                 "options": ["{{sql://ffffffffffffffffffff#row=0.account}}", "b"]},
                                seen)
            self.assertEqual((refused["answered"], refused["why"]), (False, "invalid_question"))
            self.assertEqual(shown, [])   # never shown with a hole in it
            waiting = threading.Thread(target=tool.call, daemon=True, args=(
                {"question": "Which account?",
                 "options": ["{{%s#row=0.account}}" % rid, "{{%s#row=1.account}}" % rid]},
                seen))
            waiting.start()
            for _ in range(100):
                if shown:
                    break
                time.sleep(0.02)
            self.assertEqual([o["label"] for o in shown[0]["options"]],
                             ["Croda Canada", "Croda Inc"])
            line.close("ended")
            waiting.join(5)

    def test_a_turn_detaches_its_person_from_the_warm_session(self):
        line = ap.PersonLine(lambda shown: None)
        holder = SimpleNamespace(agent=SimpleNamespace(local_tools={ap.NAME: ap.tool()}))
        with ap.attached(holder, line) as bound:
            self.assertTrue(bound)
        # the next turn on the same session (a machine ask) reaches nobody
        self.assertEqual(holder.agent.local_tools[ap.NAME].call(ASKED), ap.NO_PERSON)

    def test_only_the_persons_ask_sessions_have_the_tool_and_are_told_it(self):
        backend = MockBackend()
        reader = SimpleNamespace(key="k", session=SimpleNamespace())
        self.assertNotIn(ap.NAME, [t.spec["name"] for t in sa.write_tools(backend, reader)])
        self.assertIn(ap.NAME, [t.spec["name"] for t in sa.ask_tools(backend, reader)])
        self.assertIn(ap.PROMPT_LINE, sa.system_prompt())
        # drafts, jobs and the assistant (no one waits on them) are not told it
        for prompt in (autopilot_context.system_prompt(), autopilot_context.job_system_prompt(),
                       autopilot_context.agent_system_prompt()):
            self.assertNotIn("plx.ask_person", prompt)
        self.assertEqual(autopilot_context.session_tools(()), [])


class PersonAskBackend(MockBackend):
    """The mock backend's Ask with the Ask's own line to its person (``ask_person.for_run``)
    and a session that calls ``plx.ask_person`` once."""

    def __init__(self, arguments=ASKED) -> None:
        super().__init__()
        self.arguments = arguments
        self.results: list[dict] = []

    def ask(self, reader, request: m.AskRequest):
        events: "queue.Queue" = queue.Queue()
        line = ap.for_run(reader.session,
                          lambda shown: events.put(("ask_person", m.AskPersonEvent(**shown))))
        session = SimpleNamespace(local_tools={ap.NAME: ap.tool()})

        def turn() -> None:
            with ap.attached(session, line):
                self.results.append(session.local_tools[ap.NAME].call(self.arguments))
            events.put(("done", None))
        threading.Thread(target=turn, daemon=True).start()
        while True:
            name, payload = events.get(timeout=120)   # the person may take a while
            if name == "done":
                break
            yield name, payload
        got = self.results[-1]
        text = f"Going on with {got.get('answer') or got.get('why')}."
        yield "answer", m.AnswerPayload(
            answer_id="ans_" + (request.conversation_id or "x"), question=request.question,
            outcome="answered", direct_answer=text, hidden=m.Hidden(count=0),
            freshness=m.Freshness(), conversation_id=request.conversation_id or "x",
            latency_ms=5)


class HttpTest(unittest.TestCase):
    def client(self, backend, user: str = "staff:demo") -> TestClient:
        if getattr(backend, "work_log", None) is None:
            guard = PeopleExclusion(["11111111-2222-4333-8444-555555555555"])
            guard.attach_directory([])
            backend.work_log = wl.WorkLog(None, guard=lambda: guard)
        app = create_app(backend, DevAuth(fixture_identity("plx", [user]), mode="mock"),
                         secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        return client

    def test_pause_reload_answer_resume(self):
        backend = PersonAskBackend()
        client = self.client(backend)
        cid = "askback0001"
        asked = threading.Event()
        first: list = []

        def ask_and_reload() -> None:
            with client.stream("POST", "/api/ask",
                               json={"question": "Open orders for Croda?",
                                     "conversation_id": cid}) as resp:
                self.assertEqual(resp.status_code, 200)
                for raw in resp.iter_lines():
                    if raw.startswith("event: ask_person"):
                        asked.set()
                        break   # the page reloads while the question waits
        t = threading.Thread(target=ask_and_reload, daemon=True)
        t.start()
        self.assertTrue(asked.wait(10))
        t.join(5)
        # the reloaded page reattaches: the snapshot holds the pending question
        with client.stream("GET", f"/api/ask/runs/{cid}/stream") as resp:
            self.assertEqual(resp.status_code, 200)
            buf = []
            for raw in resp.iter_lines():
                buf.append(raw)
                if raw.startswith("data:") and buf[-2:-1] == ["event: ask_person"]:
                    first.append(json.loads(raw.split(": ", 1)[1]))
                    break
        pending = first[0]
        self.assertEqual((pending["state"], pending["question"]), ("pending", ASKED["question"]))
        self.assertEqual([o["label"] for o in pending["options"]],
                         ["Croda Inc (US)", "Croda Canada"])
        qid = pending["question_id"]
        # nobody else can answer this person's question
        other = self.client(backend, user="staff:other")
        self.assertEqual(other.post(f"/api/ask/runs/{cid}/answer",
                                    json={"question_id": qid, "option": 0}).status_code, 404)
        self.assertEqual(client.post(f"/api/ask/runs/{cid}/answer",
                                     json={"question_id": qid}).status_code, 422)
        self.assertEqual(client.post(f"/api/ask/runs/{cid}/answer",
                                     json={"question_id": "zz", "option": 0}).status_code, 404)
        got = client.post(f"/api/ask/runs/{cid}/answer", json={"question_id": qid, "option": 0})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json(), {"question_id": qid, "outcome": "answered"})
        # the same run goes on from the pick: its answer, and the question shown answered
        events = sse(client.get(f"/api/ask/runs/{cid}/stream").text)
        answer = next(d for n, d in events if n == "answer")
        self.assertEqual(answer["direct_answer"], "Going on with Croda Inc (US).")
        # the question's latest frame (a reattach may also replay the pending one first)
        shown = [d for n, d in events if n == "ask_person"]
        self.assertEqual({d["question_id"] for d in shown}, {qid})
        self.assertEqual((shown[-1]["state"], shown[-1]["answer"]),
                         ("answered", "Croda Inc (US)"))
        self.assertEqual(backend.results, [{"answered": True, "answer": "Croda Inc (US)",
                                            "option": "Croda Inc (US)"}])
        again = client.post(f"/api/ask/runs/{cid}/answer", json={"question_id": qid, "option": 1})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["outcome"], "not_pending")

    def test_a_scripts_ask_never_waits_for_a_person(self):
        backend = PersonAskBackend()
        client = self.client(backend)
        started = time.monotonic()
        got = client.post("/api/ask", json={"question": "Open orders for Croda?",
                                            "conversation_id": "script0001"},
                          headers={wl.MACHINE_ASK_HEADER: "1"})
        self.assertLess(time.monotonic() - started, 5)
        names = [n for n, _ in sse(got.text)]
        self.assertNotIn("ask_person", names)
        self.assertEqual(backend.results, [ap.NO_PERSON])


if __name__ == "__main__":
    unittest.main()
