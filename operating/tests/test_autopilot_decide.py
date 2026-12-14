"""Autopilot step 3 (``operating.autopilot_decide``): the model decides whether an event leaves
the person work, its kind in its own words and which tools prepare it; behind
``PLX_AUTOPILOT_DECIDE`` (off by default, shadow beside step 2, on in its place). Opt-in, the
screens, the write gates and the item paths stay.

SYNTHETIC fixtures only (the ``test_autopilot`` World and scripted models); evidence label:
isolated-fixture.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json
import re
import unittest

from operating import autopilot as ap
from operating import autopilot_decide as ad
from operating import autopilot_propose as pp
from operating import needs_judgement as nj
from operating import workflows as wf
from operating.tests.test_autopilot import NOW, OURS, Fixture
from operating.tests.test_autopilot_propose import Model as Step2Model, by_words
from operating.tests.test_proactive_engine import OURS_OID

OPEN_BLOCK = re.compile(r"^\[(E\d+)\]\n(.*?)(?=^\[E\d+\]\n|\Z)", re.S | re.M)


class OpenModel:
    """A scripted open model: ``read(listing)`` -> None (no work) or (kind, tools, evidence)."""

    def __init__(self, read, cost="0.01", sure=lambda listing: True):
        self.read, self.cost, self.sure = read, cost, sure
        self.prompts: list[str] = []
        self.systems: list[str] = []

    def __call__(self, system: str, prompt: str):
        self.prompts.append(prompt)
        self.systems.append(system)
        rows = []
        for key, listing in OPEN_BLOCK.findall(prompt):
            got = self.read(listing)
            row = {"event": key, "work": got is not None, "why": "read by the script"}
            if got is not None:
                kind, tools, evidence = got
                row.update(kind=kind, title=f"title {key}", when="today", prepare=tools,
                           evidence=evidence)
            if '"sure"' in system:
                row["sure"] = self.sure(listing)
            rows.append(row)
        return {"result": json.dumps({"decisions": rows}), "total_cost_usd": self.cost}


def reads(listing):
    """Work where the person is asked to act, in the model's words; the tools it names."""
    if "send 10 cases" in listing:
        return "Customer order to enter", ["order_entry"], ["Please send 10 cases"]
    if "drum count" in listing:
        return "Check the drum count", [], ["check the drum count"]
    if "lot status" in listing:
        return "QC question", ["qc_impact", "make_coffee"], ["lot status"]
    return None


class Decides(Fixture):
    def mail_set(self):
        self.order("PO-4512")
        return {
            "agree_work": self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO"),
            "agree_none": self.message(2, "Your weekly digest is ready.", subject="Digest"),
            "model_only": self.message(3, "Can you check the drum count before Friday?",
                                       subject="Drums"),
            "production_only": self.message(4, "We would like to say thanks for the visit.",
                                            subject="Thanks"),
        }

    def alarms(self, now, name):
        state = self.dir / "state"
        if not state.exists():
            state.mkdir()
            (state / "autopilot").symlink_to(self.dir / "q")
        return [c for c in pp.checks(state, now) if c["name"] == name]

    def test_off_by_default_and_a_value_not_understood_is_off_and_said(self):
        msgs = self.mail_set()
        model = OpenModel(reads)
        out = self.cycle(list(msgs.values()), proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(model))
        self.assertEqual(out["decide"], {"mode": "off"})
        self.env[ad.MODE_ENV] = "yes please"
        out = self.cycle(list(msgs.values()), proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(model))
        self.assertEqual(out["decide"], {"mode": "off", "not_understood": "yes please"})
        self.assertEqual(model.prompts, [])          # never asked while off
        self.assertNotIn("decide_shadow", out)

    def test_shadow_keeps_both_decisions_prepares_only_step_2s_and_reports_the_comparison(self):
        msgs = self.mail_set()
        self.env[ad.MODE_ENV] = "shadow"
        sent = self.message(9, "Drum count for the plant, attached.", subject="Drum count Lewis",
                            sender=OURS, to=("plant@synth-tenant.example",), customer=False)
        self.build(events=[("Email.received", sent, "2026-10-18T15:00:00Z")])
        model = OpenModel(reads)
        out = self.cycle(list(msgs.values()), proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(model))
        # production (step 2) prepared exactly as without the shadow
        self.assertEqual(out["prepared"], {"customer_po": 2})
        self.assertEqual(out["decide"], {"mode": "shadow"})
        self.assertEqual(out["decide_shadow"]["decided"], 4)
        q = self.queue()
        got = ad.report(q.conn)
        self.assertEqual({k: got[k] for k in ("rows", "both_decided", "agree", "agree_work",
                                              "agree_none", "agree_work_same_tool",
                                              "model_only", "production_only")},
                         {"rows": 4, "both_decided": 4, "agree": 2, "agree_work": 1,
                          "agree_none": 1, "agree_work_same_tool": 1, "model_only": 1,
                          "production_only": 1})
        self.assertEqual(got["open_kinds"], {"customer order to enter": 1,
                                             "check the drum count": 1})
        only = got["examples"]["model_only"][0]
        self.assertEqual((only["production"]["capability"], only["open"]["kind"]),
                         (pp.NONE, "Check the drum count"))
        # the shadow puts nothing on Needs you: the needs are step 2's two
        rows = [json.loads(b)["decision"] for (b,) in q.conn.execute("SELECT body FROM needs")]
        self.assertEqual(sorted(r["capability"] for r in rows), ["customer_po", "customer_po"])
        self.assertTrue(all("open" not in r for r in rows))
        # what the open model read: no capability list, the tools whole, the person's recent work
        prompt = model.prompts[0]
        self.assertNotIn("offered:", prompt)
        # the tools ride in the system prompt (cached), each by its own docstring
        self.assertIn("- order_entry: A customer's purchase order in a message",
                      model.systems[0])
        # the first read's compact listing: the sent mail nearest these events, said so
        self.assertIn("1 of their 1 own sent mails of the last 7 days", prompt)
        self.assertIn("Drum count Lewis", prompt)
        # never step 2's reading of the same events (its Needs-you rows of this cycle)
        self.assertIn("On their Needs you list (0):", prompt)
        self.assertNotIn("the model's title for", prompt)
        self.assertNotIn(sent, [r[0] for r in q.conn.execute("SELECT event_id FROM decide_shadow")])
        # decided once: a second cycle asks neither model again
        again = OpenModel(reads)
        self.cycle(list(msgs.values()), proposer=pp.Proposer(Step2Model(by_words)),
                   decider=ad.OpenDecider(again))
        self.assertEqual(again.prompts, [])

    def test_on_tools_run_through_the_offered_capability_with_the_models_kind(self):
        msgs = self.mail_set()
        qc = self.message(5, "What is the lot status for the drums?", subject="Lot")
        self.env[ad.MODE_ENV] = "on"
        step2 = Step2Model(by_words)
        strong = OpenModel(reads)
        out = self.cycle([*msgs.values(), qc], proposer=pp.Proposer(step2),
                         decider=ad.OpenDecider(OpenModel(reads), strong=strong))
        self.assertEqual(step2.prompts, [])           # step 2 does not decide when on
        # the strong model reads only the work that would prepare a write (the BC order)
        self.assertEqual(out["proposals"]["strong_events"], 1)
        self.assertIn("Nothing is entered or sent before the person confirms",
                      strong.systems[0])           # the strong read: whole descriptions
        seen = [listing for p in strong.prompts for _k, listing in OPEN_BLOCK.findall(p)]
        self.assertEqual(len(seen), 1)
        self.assertIn("send 10 cases", seen[0])
        self.assertEqual(out["prepared"], {"customer_po": 1})
        (item,) = self.queue().items()
        self.assertEqual(item["body"]["label"], "Customer order to enter")
        self.assertTrue(item["title"].startswith("Customer order to enter"))
        self.assertEqual(item["body"]["proposed"]["kind"], "Customer order to enter")
        self.assertEqual((out["sent"], out["writes"]), (0, 0))    # prepared only
        # tools that cannot run are refused and counted; the work stands on Needs you
        self.assertEqual(out["proposals"]["refused"], {"tool_cannot_read_event": 1,
                                                       "unknown_tool": 1})
        q = self.queue()
        owners = {r[0] for r in q.conn.execute("SELECT owner FROM needs")}
        needs, bad = nj.read_events(q.conn, owners)
        self.assertEqual(bad, 0)
        by_obj = {n.object_id: n for n in needs}
        self.assertEqual(set(by_obj), {msgs["agree_work"], msgs["model_only"], qc})
        raw = {json.loads(b)["event"]["object_id"]: json.loads(b)["decision"]
               for (b,) in q.conn.execute("SELECT body FROM needs")}
        self.assertEqual(raw[msgs["model_only"]]["capability"], ad.TODO)
        self.assertEqual(raw[qc]["open"]["refused"], ["qc_impact: tool_cannot_read_event",
                                                      "make_coffee: unknown_tool"])

    def test_unsure_goes_to_the_middle_model_with_everything_and_its_reading_stands(self):
        msgs = self.mail_set()
        self.env[ad.MODE_ENV] = "on"
        first = OpenModel(reads, sure=lambda listing: "drum count" not in listing)
        middle = OpenModel(reads, sure=lambda listing: False)     # still unsure
        strong = OpenModel(reads)
        out = self.cycle([msgs["model_only"], msgs["agree_none"]],
                         proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(first, middle=middle, strong=strong))
        self.assertEqual(out["proposals"]["middle_events"], 1)
        self.assertEqual(out["proposals"]["strong_events"], 0)   # no write at stake
        self.assertEqual(strong.prompts, [])
        self.assertEqual(out["proposals"]["reported"].get("middle_unsure_stood"), 1)
        self.assertEqual(out["proposals"]["decided"], 2)
        # every read gets the sent mail nearest the events; the small and middle reads get
        # each tool's first sentence
        self.assertIn("0 of their 0 own sent mails of the last 7 days", middle.prompts[0])
        self.assertIn("- chase: A follow-up on the person's own message", middle.systems[0])
        self.assertNotIn("Nothing is sent.", first.systems[0])

    def test_pairs_the_data_marks_as_no_person_never_reach_a_model(self):
        msgs = self.mail_set()
        self.env[ad.MODE_ENV] = "shadow"
        digest = msgs["agree_none"]
        marks = lambda events: {str(e["event_id"]): ad.MAIL_MARK for e in events  # noqa: E731
                                if e.get("object_id") == digest}
        model = OpenModel(reads)
        out = self.cycle(list(msgs.values()), proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(model, flags=marks))
        listed = [l for p in model.prompts for _k, l in OPEN_BLOCK.findall(p)]
        self.assertEqual(len(listed), 3)
        self.assertFalse(any("weekly digest" in l for l in listed))
        self.assertEqual(out["decide_shadow"]["reported"]["data_marked_no_person"], 1)
        self.assertEqual(out["decide_shadow"]["decided"], 4)
        got = ad.report(self.queue().conn)
        none = [x["open"] for x in got["examples"]["agree_none"]]
        self.assertEqual([(x["model"], x["why"]) for x in none], [("data", ad.MAIL_MARK)])
        # marks that cannot be read: said, and every pair goes to the model
        self.setUp()
        msgs = self.mail_set()
        self.env[ad.MODE_ENV] = "shadow"

        def broken(events):
            raise ConnectionError("no database")
        model = OpenModel(reads)
        out = self.cycle(list(msgs.values()), proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(model, flags=broken))
        self.assertEqual(len([1 for p in model.prompts for _ in OPEN_BLOCK.findall(p)]), 4)
        self.assertEqual(out["decide_shadow"]["reported"],
                         {"data_marks_unreadable:ConnectionError": 1})

    def test_the_data_marks_read_the_stored_flags_by_handle(self):
        asked = []

        class Conn:
            def execute(self, sql, args):
                asked.append(sql)
                rows = [("m1",)] if "biz.emails" in sql else [("t1",)]
                return type("R", (), {"fetchall": lambda self: rows})()

            def close(self):
                pass
        flags = ad.data_flags(lambda: Conn())
        got = flags([{"event_id": "e1", "event_type": "message.received", "channel": "mail",
                      "handles": ["m1"]},
                     {"event_id": "e2", "event_type": "message.received", "channel": "mail",
                      "handles": ["m2"]},
                     {"event_id": "e3", "event_type": "message.received", "channel": "teams",
                      "handles": ["t1"]},
                     {"event_id": "e4", "event_type": "message.waiting", "handles": ["m9"]}])
        self.assertEqual(got, {"e1": ad.MAIL_MARK, "e3": ad.CHAT_MARK})
        self.assertTrue(any("is_bulk" in q for q in asked))
        self.assertTrue(any("author_kind = 'application'" in q for q in asked))
        self.assertEqual(flags([]), {})

    def test_on_a_tool_the_person_has_not_opted_into_never_runs(self):
        msgs = self.mail_set()
        self.env[ad.MODE_ENV] = "on"
        flow = wf.of_item("customer_po", {})
        out = self.cycle([msgs["agree_work"]], proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(OpenModel(reads)),
                         gate=lambda owner, workflow, roles: workflow != flow)
        self.assertEqual(out["prepared"], {})
        self.assertEqual(out["proposals"]["refused"], {"tool_not_offered": 1})
        self.assertEqual(self.queue().items(), [])

    def test_screened_events_never_reach_the_open_model(self):
        pay = self.message(6, "Please confirm your details.", subject="Your pay stub")
        for how in ("shadow", "on"):
            with self.subTest(how=how):
                self.env[ad.MODE_ENV] = how
                model = OpenModel(reads)
                out = self.cycle([pay], proposer=pp.Proposer(Step2Model(by_words)),
                                 decider=ad.OpenDecider(model))
                self.assertEqual((model.prompts, out["prepared"]), ([], {}))

    def test_its_own_ceiling_leaves_events_waiting_and_alarms(self):
        msgs = self.mail_set()
        self.env[ad.MODE_ENV] = "on"
        out = self.cycle([msgs["agree_work"]], proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(OpenModel(reads), run_usd=Decimal("0")))
        self.assertEqual(out["prepared"], {})
        self.assertIn("ceiling", out["proposals"]["ceiling"])
        (state,) = self.queue().conn.execute("SELECT state || ':' || reason FROM events "
                                             "WHERE event_type = 'message.received'")
        self.assertEqual(state[0], "deferred:" + ap.PROPOSE_WAITING)
        (check,) = self.alarms(NOW, "autopilot_decide")
        self.assertEqual(check["state"], "breach")
        later = NOW + timedelta(minutes=1)
        out = self.cycle([msgs["agree_work"]], proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(OpenModel(reads)), now=later)
        self.assertEqual(out["prepared"], {"customer_po": 1})
        (check,) = self.alarms(later, "autopilot_decide")
        self.assertEqual(check["state"], "ok")

    def test_a_reply_without_work_true_or_false_leaves_the_event_waiting(self):
        msgs = self.mail_set()
        self.env[ad.MODE_ENV] = "on"

        def vague(system, prompt):
            keys = [k for k, _l in OPEN_BLOCK.findall(prompt)]
            return {"result": json.dumps({"decisions": [
                {"event": k, "work": "maybe", "why": "?"} for k in keys]}),
                "total_cost_usd": "0.01"}
        out = self.cycle([msgs["agree_work"]], proposer=pp.Proposer(Step2Model(by_words)),
                         decider=ad.OpenDecider(vague))
        self.assertEqual(out["prepared"], {})
        self.assertEqual(out["proposals"]["refused"], {"work_unstated": 1, "undecided": 1})

    def test_every_event_kept_once_in_the_shadow_at_1_10_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.order("PO-4512")
                self.env[ad.MODE_ENV] = "shadow"
                msgs = [self.message(i, f"Please send 10 cases of lot {i:03d}, PO PO-4512.",
                                     subject=f"PO {i}") for i in range(1, n + 1)]
                model = OpenModel(reads)
                reg = ap.load_registry()
                reg = {**reg, "limits": {**reg["limits"], "per_owner_per_hour": 1000}}
                out = self.cycle(msgs, proposer=pp.Proposer(Step2Model(by_words)),
                                 decider=ad.OpenDecider(model, page_chars=4000), registry=reg)
                asked = [k for p in model.prompts for k, _l in OPEN_BLOCK.findall(p)]
                self.assertEqual(len(asked), n)
                rows = self.queue().conn.execute(
                    "SELECT count(*), count(DISTINCT event_id) FROM decide_shadow").fetchone()
                self.assertEqual(tuple(rows), (n, n))
                self.assertEqual(ad.report(self.queue().conn)["agree_work_same_tool"], n)
                self.assertEqual(out["decide_shadow"]["pages"], len(model.prompts))

    def test_recent_work_is_read_up_front_never_from_the_pass_worker_threads(self):
        """The pass reads people in worker threads; a lazy read on the queue's connection
        from them failed on real data (12-09 pilot: "bad parameter or other API misuse").
        Everything is read when the reader is made: it answers after the queue is closed."""
        from concurrent.futures import ThreadPoolExecutor
        q = ap.Queue(self.dir / "q2" / ap.QUEUE_FILE)
        read = ad.recent_reader(None, q, {OURS_OID: {OURS}, "pool:quality": ()}, NOW, 7)
        q.close()
        with ThreadPoolExecutor(4) as pool:
            got = list(pool.map(lambda o: read.compact(o, []),
                                [OURS_OID, OURS_OID, "pool:quality", "someone-else"]))
        self.assertIn("Their sent mail could not be read", got[0])   # no store: said
        self.assertIn("Their open Autopilot items (0):", got[0])
        self.assertEqual(got[0], got[1])
        self.assertIn("shared list", got[2])
        self.assertIn("not read for this person", got[3])

    def test_every_tool_is_a_handler_described_by_its_own_docstring(self):
        reg = ap.load_registry()
        known, undescribed = ad.tools(reg)
        self.assertEqual(undescribed, [])
        self.assertTrue(known and all(t.does and t.reads for t in known.values()))
        self.assertNotIn(ad.TODO, {a["id"] for a in reg["autopilots"]})


if __name__ == "__main__":
    unittest.main()
