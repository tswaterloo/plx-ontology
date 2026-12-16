"""The model decides which events get Autopilot work (``operating.autopilot_propose``) in place
of the registry's ``when`` conditions; screens, opt-in, confirm and the plumbing limits stay.

SYNTHETIC fixtures only (the ``test_autopilot`` World and a scripted model); evidence label:
isolated-fixture.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json
import re
import unittest

from operating import autopilot as ap
from operating import autopilot_propose as pp
from operating.tests.autopilot_rules_model import RulesModel
from operating.tests.test_autopilot import NOW, OURS, Fixture
from operating.tests.test_proactive_engine import OURS_OID
from operating.tests.test_proactive_threads import BOSS

BLOCK = re.compile(r"^\[(E\d+)\] offered: ([^\n]*)\n(.*?)(?=^\[E\d+\] offered: |\Z)",
                   re.S | re.M)


class Model:
    """A scripted model: ``choose(listing, offered)`` -> (capability, evidence) per event."""

    def __init__(self, choose, cost="0.01", fail=False, omit=(), sure=lambda listing: True,
                 when=lambda listing: "today"):
        self.choose, self.cost, self.fail, self.omit = choose, cost, fail, set(omit)
        self.sure, self.when = sure, when
        self.prompts: list[str] = []
        self.systems: list[str] = []

    def __call__(self, system: str, prompt: str):
        self.prompts.append(prompt)
        self.systems.append(system)
        if self.fail:
            raise RuntimeError("model down")
        rows = []
        for key, offered, listing in BLOCK.findall(prompt):
            if any(o in listing for o in self.omit):
                continue
            cap, evidence = self.choose(listing, offered.split(", "))
            rows.append({"event": key, "capability": cap, "why": f"because {cap}",
                         "evidence": evidence, "title": f"the model's title for {key}",
                         "when": self.when(listing),
                         **({"sure": self.sure(listing)} if '"sure"' in system else {})})
        return {"result": json.dumps({"decisions": rows}), "total_cost_usd": self.cost}


def by_words(listing, offered):
    """Work only where the person is asked to act; the evidence is the asking sentence."""
    for line in listing.splitlines():
        if "please" in line.lower() or "would like" in line.lower():
            return ("customer_po" if "customer_po" in offered else offered[0]), [line.strip()]
    return pp.NONE, []


class ModelDecides(Fixture):
    def run_model(self, ids, fake, **kw):
        proposer = pp.Proposer(fake, **kw)
        return self.cycle(ids, proposer=proposer)

    def alarms(self, now, name):
        """The ops alarm checks over this fixture's queue (a state dir whose ``autopilot``
        is the fixture's queue directory)."""
        state = self.dir / "state"
        if not state.exists():
            state.mkdir()
            (state / "autopilot").symlink_to(self.dir / "q")
        return [c for c in pp.checks(state, now) if c["name"] == name]

    def test_the_model_not_the_conditions_decides_and_its_reason_rides_on_the_item(self):
        self.order("PO-4512", on_hand="50", need="10")
        # the old rules' customer_po regex matches this one; the model reads it as done
        matched = self.message(1, "Our PO PO-4512 for 10 cases is attached, no action needed: "
                                  "already entered by your team yesterday.",
                               subject="New PO PO-4512")
        # no rule's words: the old rules prepare nothing; the model reads an order
        missed = self.message(2, "We would like 40 more cases of SYN-1 next week, PO PO-4512.",
                              subject="More cases")
        self.assertEqual(self.cycle([matched], name="rules.sqlite", proposer=RulesModel())
                         ["prepared"], {"customer_po": 1})   # the old rules took it
        with self.queue().conn as c:
            c.execute("DELETE FROM items")
            c.execute("DELETE FROM events")
        model = Model(by_words)
        out = self.run_model([matched, missed], model)
        self.assertEqual(out["prepared"], {"customer_po": 1})
        (item,) = self.queue().items()
        (oid,) = self.queue().conn.execute("SELECT object_id FROM events WHERE event_id = ?",
                                           (item["event_id"],)).fetchone()
        self.assertEqual(oid, missed)
        why = item["body"]["proposed"]
        self.assertEqual(why["capability"], "customer_po")
        self.assertTrue(why["evidence"] and all(e in model.prompts[0] for e in why["evidence"]))
        self.assertEqual((out["sent"], out["writes"]), (0, 0))   # prepared only, never sent
        self.assertEqual(out["proposals"]["decided"], 2)
        self.assertEqual(out["proposals"]["cost_usd"], "0.01")
        # decided once: taken in again, nothing is asked again and nothing doubles
        again = self.run_model([matched, missed], model)
        self.assertEqual((len(model.prompts), again["prepared"]), (1, {}))

    def test_chosen_events_are_the_persons_needs_in_the_models_words_kept_after_the_event(self):
        """Home's "Needs you" reads what the model chose work for, as the model wrote it
        (``needs_judgement``): its title, reason, quoted words and ``when``; nothing the
        model chose "none" for; kept after the event is processed. A ``when`` the model did
        not state in the known words is kept as unstated and counted, never guessed."""
        from operating import needs_judgement as nj
        self.order("PO-4512")
        asked = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        later = self.message(2, "We would like a call about next year, PO PO-4512.",
                             subject="Next year")
        notice = self.message(3, "Your weekly digest is ready.", subject="Digest")
        model = Model(by_words, when=lambda listing: "now" if "send 10" in listing
                      else "whenever")
        out = self.run_model([asked, later, notice], model)
        self.assertEqual(out["proposals"]["reported"], {"when_unstated": 1})
        q = self.queue()
        owners = {r[0] for r in q.conn.execute("SELECT owner FROM needs")}
        got, bad = nj.read_events(q.conn, owners)
        self.assertEqual(bad, 0)
        by_obj = {n.object_id: n for n in got}
        self.assertEqual(set(by_obj), {asked, later})       # the notice: none, not a need
        first = by_obj[asked]
        self.assertEqual((first.when, first.capability, first.source),
                         ("now", "customer_po", "message"))
        self.assertTrue(first.title.startswith("the model's title for"))
        self.assertEqual(first.why, ("because customer_po",))
        self.assertTrue(first.evidence and all(e in model.prompts[0] for e in first.evidence))
        self.assertEqual(by_obj[later].when, nj.UNSTATED)
        # processed events keep their needs (the cycle's decisions go, the needs stay)
        self.assertEqual(q.conn.execute("SELECT count(*) FROM events WHERE state IN "
                                        "('new', 'deferred')").fetchone()[0], 0)
        self.assertEqual(len(nj.read_events(q.conn, owners)[0]), 2)
        # the model's order: its when first, unstated last
        self.assertEqual([n.when for n in nj.order(got)], ["now", nj.UNSTATED])

    def test_a_records_fields_reach_the_model_as_words_never_json(self):
        """12-14: the model quoted ``requested_by": "vince@...`` from a record event's fields
        given as JSON, and a person read those fragments. Fields are one ``name: value`` a
        line, so its quotes are words; nothing of the record is lost."""
        cand = pp.Candidate(event={"event_type": "job_approval", "object_type": "MCApproval",
                                   "fields": {"requested_by": "vince@x.com", "status": "pending",
                                              "gate_scope": '{"pr": 4592}'},
                                   "records": ["mc://live/approvals/apg_1@v1"]},
                            owner="o", offered=["do"])
        line = pp.line_of("E1", cand)
        self.assertIn("\n  requested_by: vince@x.com\n  status: pending", line)
        self.assertIn('gate_scope: {"pr": 4592}', line)            # a value stays as written
        self.assertNotIn('"requested_by"', line)
        self.assertIn("records: mc://live/approvals/apg_1@v1", line)

    def test_quotes_taken_from_json_are_asked_again_once_through_the_normal_pass(self):
        """The needs whose quotes came from a record's fields as JSON (and only those) are
        judged again by the model on request, once: its new decision replaces the kept one,
        a need it now says needs nothing is dropped, nothing stored is rewritten by a rule."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from operating import autopilot as apm
        from operating import needs_judgement as nj
        from operating.autopilot_queue import Queue
        rec = {"event_type": "job_approval", "object_type": "MCApproval", "at": "2026-12-13",
               "fields": {"requested_by": "vince@x.com", "status": "pending"}}
        mail = {"event_type": "email", "channel": "mail", "at": "2026-12-13", "text": "Send it."}
        with tempfile.TemporaryDirectory() as tmp:
            q = Queue(Path(tmp) / "autopilot.sqlite")
            with q.conn:
                for eid, ev, said in (("e1", rec, ['requested_by": "vince@x.com']),
                                      ("e2", rec, ['status": "pending']),
                                      ("e3", mail, ["Send it."])):
                    q.conn.execute("INSERT INTO events (event_id, event_type, object_id, object_type, "
                                   "seen_at, body) VALUES (?, ?, ?, ?, ?, ?)",
                                   (eid, ev["event_type"], eid, ev.get("object_type") or "Email",
                                    "2026-12-13", json.dumps({**ev, "event_id": eid})))
                    nj.keep(q.conn, "o1", {**ev, "event_id": eid},
                            {"capability": "do", "evidence": said, "title": "old"}, NOW)
                    q.set_meta(pp.DECIDED_PREFIX + eid, {"o1": {"capability": "do"}})
            self.assertEqual(apm.rejudge_pairs(q), {"e1": ["o1"], "e2": ["o1"]})
            q.set_meta(apm.REJUDGE_REQUEST, {"requested_at": "T1", "pairs": {"e1": ["o1"], "e2": ["o1"]}})
            asked = []

            class Model:
                context = "ctx"

                def decide(self, queue, cands, registry, persons, now):
                    for c in cands:
                        eid = c.event["event_id"]
                        asked.append(eid)
                        work = eid == "e1"
                        d = {"capability": "do" if work else pp.NONE, "evidence": ["requested_by: vince@x.com"] if work else [], "title": "new"}
                        queue.set_meta(pp.DECIDED_PREFIX + eid, {c.owner: d})
                        if work:
                            nj.keep(queue.conn, c.owner, c.event, d, now)
                    return pp.Pass()

            run = lambda: apm.rejudge_requested(
                None, q, people=mock.Mock(unavailable=False), registry={}, gate=None, now=NOW,
                environ={}, proposer_of=Model)
            with mock.patch.object(apm, "_people_maps", return_value=({}, {}, {})), \
                    mock.patch.object(apm, "_roles", return_value={}), \
                    mock.patch.object(apm.autopilot_offer, "candidates", side_effect=lambda st, queue, evs, *a, **k: [pp.Candidate(event=e, owner="o1", offered=["do"]) for e in evs]), \
                    mock.patch.object(apm.autopilot_offer, "persons", return_value={}):
                got = run()
                self.assertEqual((got["status"], got["pairs"], got["dropped"]), ("complete", 2, 1))
                self.assertEqual(sorted(asked), ["e1", "e2"])
                self.assertIsNone(q.meta(apm.REJUDGE_REQUEST))
                self.assertEqual(run(), {"status": "none"})          # once
            rows = {e: json.loads(b)["decision"] for e, b in q.conn.execute("SELECT event_id, body FROM needs")}
            self.assertEqual(sorted(rows), ["e1", "e3"])               # e2: the model said none
            self.assertEqual(rows["e1"]["evidence"], ["requested_by: vince@x.com"])
            self.assertEqual(rows["e3"]["title"], "old")               # never asked: untouched
            q.close()

    def test_a_need_whose_source_moved_is_asked_again_with_what_came_after(self):
        """12-15 owner: Needs you led with alarms long recovered and approvals long decided.
        A kept need is put to the model again when its source moved after the judgement (a
        later event on the same record, conversation or sender in the same mailbox) or its
        own ``when`` passed; never one whose work is closed; once per move. Asked again, the
        model reads what came after the event, only what the person may see."""
        import tempfile
        from pathlib import Path
        from operating import autopilot as apm
        from operating import needs_judgement as nj
        from operating.autopilot_queue import Queue
        iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        t0 = NOW - timedelta(hours=30)
        box, other = "mail:o1-box", "mail:o2-box"

        def mail(eid, at, subject, aud=box, sender="alarms@x.com", conv=None, cleared=True):
            return {"event_id": eid, "event_type": "message.received", "channel": "mail",
                    "at": iso(at), "audience": aud, "sender": sender, "subject": subject,
                    "conversation_id": conv or f"c-{eid}", "cleared": cleared}
        with tempfile.TemporaryDirectory() as tmp:
            q = Queue(Path(tmp) / "autopilot.sqlite")
            evs = [mail("open1", t0, "OPEN critical: restore test failed"),
                   mail("calm", NOW - timedelta(hours=2), "Lunch order?", sender="ana@x.com"),
                   mail("done1", t0, "Please sign", sender="ana@x.com"),
                   mail("old", NOW - timedelta(days=3), "Quote by Friday?", sender="bo@x.com"),
                   # after: the recovery (same sender, same mailbox), the same sender in
                   # another person's mailbox, and one the people screen stops
                   mail("rec1", t0 + timedelta(hours=3), "RECOVERED critical: restore test"),
                   mail("elsewhere", t0 + timedelta(hours=4), "OPEN: someone else's", aud=other),
                   mail("barred", t0 + timedelta(hours=5), "private", cleared=False)]
            with q.conn:
                for e in evs:
                    q.conn.execute("INSERT INTO events (event_id, event_type, object_id, object_type, "
                                   "at, seen_at, body) VALUES (?, ?, ?, 'Email', ?, ?, ?)",
                                   (e["event_id"], e["event_type"], e["event_id"], e["at"],
                                    e["at"], json.dumps(e)))
                when = {"open1": "now", "calm": "today", "done1": "today", "old": "soon"}
                for e in evs[:4]:
                    decided = NOW - timedelta(hours=1) if e["event_id"] == "calm" else \
                        (NOW - timedelta(days=2, hours=23) if e["event_id"] == "old" else t0 + timedelta(hours=1))
                    nj.keep(q.conn, "o1", e, {"capability": "do", "title": e["subject"],
                                              "when": when[e["event_id"]]}, decided)
                q.conn.execute("INSERT INTO items (item_id, event_id, autopilot, owner, title, body, "
                               "audiences, markings, citations, due_at, created_at, state, "
                               "done_reason, done_at) VALUES ('i1', 'done1', 'assistant', 'o1', 't', "
                               "'{}', '[]', '[]', '[]', '', '', 'done', 'owner_replied', ?)", (iso(t0),))
            # open1: a later mail from its sender in the same mailbox, seen after the judgement;
            # calm: nothing since and its "today" has not passed; done1: its work is closed;
            # old: nothing since, "soon" not yet passed (96 h)
            self.assertEqual(apm.moved_pairs(q, NOW), {"open1": ["o1"]})
            self.assertEqual(apm.moved_pairs(q, NOW + timedelta(hours=25))["old"], ["o1"])
            self.assertEqual(apm.request_moved(q, NOW)["status"], "requested")
            self.assertEqual(q.meta(apm.REJUDGE_REQUEST)["pairs"], {"open1": ["o1"]})
            self.assertEqual(apm.request_moved(q, NOW), {"status": "pending"})
            with q.conn:
                q.conn.execute("DELETE FROM meta WHERE key = ?", (apm.REJUDGE_REQUEST,))
            self.assertEqual(apm.request_moved(q, NOW), {"status": "none"})   # once per move
            ctx = apm.since_context(q, None, lambda e, o: {"earlier": ["before"]})
            got = ctx(evs[0], "o1")
            self.assertEqual(got["earlier"], ["before"])
            said = "\n".join(got[apm.SINCE_KEY])
            self.assertIn("RECOVERED critical: restore test", said)
            self.assertNotIn("someone else", said)          # another person's mailbox
            self.assertNotIn("private", said)               # the people screen stops it
            self.assertEqual(ctx(evs[3], "o1")[apm.SINCE_KEY], ["nothing has come since"])
            q.close()

    def test_screened_events_never_reach_the_model(self):
        pay = self.message(6, "Please confirm your details.", subject="Your pay stub")
        fake = Model(by_words)
        out = self.run_model([pay], fake)
        self.assertEqual(out["prepared"], {})
        self.assertEqual(fake.prompts, [])
        self.assertEqual(out["skipped"]["pay_or_hr"], 1)
        # an event the people screen does not clear is never offered to the model
        barred = {"event_id": "ev-x", "event_type": "message.received", "cleared": False,
                  "text": "Please send 10 cases."}
        self.assertEqual(ap.autopilot_offer.screen(barred, None), "participants_not_cleared")

    def test_unoffered_capability_is_refused_unfound_evidence_only_reported(self):
        self.order("PO-4512")
        a = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        b = self.message(2, "Please ship the rest, PO PO-4512.", subject="PO")
        c = self.message(3, "Please hold the order, PO PO-4512.", subject="PO")

        def lies(listing, offered):
            if "send 10" in listing:
                return "customer_po", ["words the message never said"]
            if "ship the rest" in listing:
                return "qc_hold", ["Please ship the rest"]      # not offered for a message
            return "customer_po", ["Please hold the order"]
        out = self.run_model([a, b, c], Model(lies))
        # a capability not offered to the person is never prepared (permission, plumbing);
        # evidence the model stated that is not in the event is said on the item and
        # counted, never relabelled: the model's reading stands (rule 11: no checker)
        self.assertEqual(out["prepared"], {"customer_po": 2})
        self.assertEqual(out["proposals"]["refused"], {"capability_not_offered": 1})
        self.assertEqual(out["proposals"]["reported"], {"evidence_not_in_event": 1})
        got = {tuple(i["body"]["proposed"]["evidence"]):
               i["body"]["proposed"].get("evidence_not_in_event") for i in self.queue().items()}
        self.assertEqual(got, {("Please hold the order",): None,
                               (): ["words the message never said"]})

    def test_unknown_or_missing_decisions_leave_the_event_waiting_never_guessed(self):
        self.order("PO-4512")
        a = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        out = self.run_model([a], Model(by_words, omit=("send 10",)))
        self.assertEqual((out["prepared"], out["proposals"]["refused"]), ({}, {"undecided": 1}))
        (state,) = self.queue().conn.execute("SELECT state || ':' || reason FROM events "
                                             "WHERE event_type = 'message.received'")
        self.assertEqual(state[0], "deferred:" + ap.PROPOSE_WAITING)
        # the next cycle asks again and prepares it
        out = self.run_model([a], Model(by_words))
        self.assertEqual(out["prepared"], {"customer_po": 1})

    def test_ceiling_and_failure_wait_and_alarm(self):
        self.order("PO-4512")
        a = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        out = self.run_model([a], Model(by_words), run_usd=Decimal("0"))
        self.assertEqual(out["prepared"], {})
        self.assertIn("ceiling", out["proposals"]["ceiling"])
        (check,) = self.alarms(NOW, "autopilot_propose")
        self.assertEqual(check["state"], "breach")
        down = Model(by_words, fail=True)
        out = self.run_model([a], down)
        self.assertEqual((out["prepared"], out["proposals"]["failed_count"]), ({}, 1))
        # backed off: the next cycle within the wait does not call again
        self.run_model([a], down)
        self.assertEqual(len(down.prompts), 1)
        (check,) = self.alarms(NOW, "autopilot_propose")
        self.assertEqual(check["state"], "breach")
        # after the wait a working model decides it; quiet again
        later = NOW + timedelta(minutes=pp.BACKOFF_MINUTES + 1)
        out = self.cycle([a], proposer=pp.Proposer(Model(by_words)), now=later)
        self.assertEqual(out["prepared"], {"customer_po": 1})
        (check,) = self.alarms(later, "autopilot_propose")
        self.assertEqual(check["state"], "ok")

    def test_small_model_reads_first_and_the_strong_model_only_what_it_was_not_sure_of(self):
        self.order("PO-4512")
        plain = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        hard = self.message(2, "Please ship 5 more on PO PO-4512, as discussed on the call.",
                            subject="Re: PO")
        small = Model(by_words, cost="0.001", sure=lambda listing: "as discussed" not in listing)
        big = Model(by_words, cost="0.05")
        out = self.run_model([plain, hard], small, strong=big, model="haiku",
                             strong_model="opus")
        # the first read decides what it is sure of; the strong model reads the rest alone
        # and its reading stands; both calls' cost is the cycle's
        self.assertEqual(out["prepared"], {"customer_po": 2})
        self.assertEqual((len(small.prompts), len(big.prompts)), (1, 1))
        self.assertIn('"sure"', small.systems[0])
        self.assertNotIn('"sure"', big.systems[0])
        self.assertEqual(len(BLOCK.findall(big.prompts[0])), 1)
        self.assertIn("as discussed", big.prompts[0])
        self.assertNotIn("send 10 cases", big.prompts[0])
        p = out["proposals"]
        self.assertEqual((p["calls"], p["strong_calls"], p["strong_events"], p["decided"],
                          p["cost_usd"]), (2, 1, 1, 2, "0.051"))
        # each item says whose reading made it
        got = {i["body"]["proposed"]["model"]: i["body"]["happened"] for i in self.queue().items()}
        self.assertEqual(set(got), {"haiku", "opus"})
        self.assertEqual((got["opus"]["object_id"], got["haiku"]["object_id"]), (hard, plain))

    def test_a_middle_read_takes_what_the_first_was_unsure_of_and_passes_on_its_own_doubts(self):
        self.order("PO-4512")
        plain = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        hard = self.message(2, "Please ship 5 more on PO PO-4512, as discussed.", subject="Re")
        harder = self.message(3, "Please hold PO PO-4512 as agreed earlier.", subject="Re 2")
        small = Model(by_words, cost="0.001", sure=lambda listing: "send 10" in listing)
        middle = Model(by_words, cost="0.01", sure=lambda listing: "as discussed" in listing)
        big = Model(by_words, cost="0.05")
        out = self.run_model([plain, hard, harder], small, strong=big, middle=middle,
                             model="haiku", middle_model="sonnet", strong_model="opus")
        self.assertEqual(out["prepared"], {"customer_po": 3})
        # the middle read is asked as a first read (it says whether it is sure)
        self.assertIn('"sure"', middle.systems[0])
        self.assertEqual(len(BLOCK.findall(middle.prompts[0])), 2)
        self.assertEqual(len(BLOCK.findall(big.prompts[0])), 1)
        self.assertIn("as agreed earlier", big.prompts[0])
        p = out["proposals"]
        self.assertEqual((p["calls"], p["strong_calls"], p["middle_events"],
                          p["strong_events"], p["cost_usd"]), (3, 2, 2, 1, "0.061"))
        got = {i["body"]["happened"]["object_id"]: i["body"]["proposed"]["model"]
               for i in self.queue().items()}
        self.assertEqual(got, {plain: "haiku", hard: "sonnet", harder: "opus"})

    def test_strong_model_failing_leaves_its_events_waiting_and_alarmed(self):
        self.order("PO-4512")
        plain = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        hard = self.message(2, "Please see the attached, as discussed.", subject="Re: PO")
        small = Model(by_words, sure=lambda listing: "as discussed" not in listing)
        out = self.run_model([plain, hard], small, strong=Model(by_words, fail=True))
        self.assertEqual(out["prepared"], {"customer_po": 1})      # the sure one only
        self.assertEqual(out["proposals"]["failed_count"], 1)
        states = dict(self.queue().conn.execute(
            "SELECT object_id, state || ':' || coalesce(reason, '') FROM events"))
        self.assertEqual(states[hard], "deferred:" + ap.PROPOSE_WAITING)
        (check,) = self.alarms(NOW, "autopilot_propose")
        self.assertEqual(check["state"], "breach")

    def test_model_pass_off_is_said_and_alarmed_never_silent(self):
        self.assertIsNone(pp.from_environ({}))
        self.assertIsNone(pp.from_environ({pp.MODEL_ENV: "off"}))
        self.assertIsNotNone(pp.from_environ({pp.MODEL_ENV: "haiku"}))
        self.order("PO-4512")
        a = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        # no model: nothing else decides; nothing is prepared, the event waits, alarmed
        out = self.cycle([a])
        self.assertEqual(out["prepared"], {})
        (state,) = self.queue().conn.execute(
            "SELECT state || ':' || reason FROM events WHERE object_id = ?", (a,)).fetchone()
        self.assertEqual(state, "deferred:" + ap.PROPOSE_WAITING)
        (check,) = self.alarms(NOW, "autopilot_propose")
        self.assertEqual(check["state"], "breach")
        self.assertIn(pp.MODEL_ENV, check["detail"])
        # the registry holds no condition that could decide in its place
        for cap in ap.load_registry()["autopilots"]:
            self.assertLessEqual(set(cap.get("when") or {}), {"object_type_in", "status_in"})
        with self.assertRaises(ap.RegistryInvalid):
            reg = ap.load_registry()
            reg["autopilots"][0]["when"] = {"intents_any": ["customer_po"]}
            ap.validate_registry(reg)

    def test_copied_and_group_messages_reach_the_model_which_decides(self):
        """Owner 12-09: mail the person is only copied on, and a group message not addressed
        to them, are offered to the model like any other; it decides."""
        self.order("PO-4512")
        cc = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO",
                          to=("someone.else@synth-tenant.example",), cc=(OURS,))
        cc2 = self.message(2, "Please send 20 cases, PO PO-4512.", subject="PO 2",
                           to=("someone.else@synth-tenant.example",), cc=(OURS,))
        fake = Model(by_words)
        out = self.run_model([cc], fake)
        self.assertEqual(len(BLOCK.findall(fake.prompts[0])), 1)
        self.assertEqual(out["prepared"], {"customer_po": 1})
        quiet = Model(lambda listing, offered: (pp.NONE, []))
        out = self.run_model([cc2], quiet)
        self.assertEqual((len(quiet.prompts), out["prepared"]), (1, {}))

    def test_both_reads_get_the_conversation_beside_the_message(self):
        self.order("PO-4512")
        hard = self.message(2, "Please ship 5 more on PO PO-4512, as discussed.", subject="PO")
        small = Model(by_words, sure=lambda listing: False)
        big = Model(by_words)
        seen = []

        def context(event, owner):
            seen.append(owner)
            return {"earlier": ["Buyer: can you do 5 more?", "Us: yes, send the PO"]}
        self.run_model([hard], small, strong=big, context=context)
        # both reads get it (12-08 pilot: the first read without it sent 82 of 132 events
        # to the strong model); it is read once per event and person
        for prompt in (small.prompts[0], big.prompts[0]):
            self.assertIn("earlier (read beside the message):", prompt)
            self.assertIn("Us: yes, send the PO", prompt)
        self.assertEqual(seen, [OURS_OID])

    def test_items_already_open_are_judged_once_by_the_model_into_needs(self):
        """Owner 12-09: Home showed items the rules opened before the model pass existed.
        ``backfill_needs`` puts every open item's event to the model for its owner, as a
        new event is: what it chooses work for becomes a need in its words, what it says
        needs nothing does not; a second run asks nothing ($0); an item whose event is gone
        is counted, never judged by a guess; no model: blocked, said."""
        from operating import needs_judgement as nj
        from operating import proactive_engine as pe
        from operating.tests.test_autopilot import people
        self.order("PO-4512")
        asked = self.message(1, "Please send 10 cases, PO PO-4512.", subject="PO")
        done = self.message(2, "Please send 20 cases, PO PO-4512.", subject="PO 2")
        # items opened before (the earlier judgement), then that judgement forgotten
        self.assertEqual(self.run_model([asked, done], Model(by_words))["prepared"],
                         {"customer_po": 2})
        q = self.queue()
        with q.conn:                      # as before the model pass: open items, no judgement
            q.conn.execute("DELETE FROM needs")
            q.conn.execute("DELETE FROM meta WHERE key LIKE ?", (pp.DECIDED_PREFIX + "%",))
            q.conn.execute("INSERT INTO items SELECT 'gone-item', 'gone-event', autopilot, "
                           "owner, title, body, audiences, markings, citations, due_at, "
                           "created_at, 'open', NULL, NULL, NULL, NULL FROM items LIMIT 1")
        model = Model(lambda listing, offered: ("customer_po", ["Please send 10 cases"])
                      if "10 cases" in listing else (pp.NONE, []))
        st = pe._Store(self.dir / "s.sqlite", threads=1)
        self.addCleanup(st.close)
        run = lambda proposer: ap.backfill_needs(  # noqa: E731
            st, q, people=people(), registry=ap.load_registry(), gate=None, now=NOW,
            environ=self.env, proposer=proposer)
        self.assertEqual(run(None)["status"], "blocked")
        out = run(pp.Proposer(model))
        self.assertEqual((out["status"], out["open_items"], out["candidates"]),
                         ("complete", 3, 2), out)
        self.assertEqual(out["said"], {"event_gone": 1})
        self.assertEqual((out["proposals"]["decided"], out["proposals"]["proposed"]), (2, 1))
        got, bad = nj.read_events(q.conn, {OURS_OID})
        self.assertEqual(([n.object_id for n in got], bad), ([asked], 0))
        self.assertEqual(got[0].evidence, ("Please send 10 cases",))
        again = run(pp.Proposer(model))
        self.assertEqual((len(model.prompts), again["proposals"]["calls"]), (1, 0))
        # the follow cycle runs it itself (12-09: the hand-run command could not reach the
        # store): until one run is complete, then never again; a failure is said, retried
        once = lambda proposer_of: ap.backfill_once(  # noqa: E731
            st, q, people=people(), registry=ap.load_registry(), gate=None, now=NOW,
            environ=self.env, proposer_of=proposer_of)
        self.assertEqual(once(lambda: None)["status"], "blocked")
        self.assertIsNone(q.meta(ap.BACKFILL_DONE))

        def broken():
            raise RuntimeError("model unreachable")
        self.assertEqual(once(broken),
                         {"status": "failed", "error": "RuntimeError: model unreachable"})
        self.assertIsNone(q.meta(ap.BACKFILL_DONE))
        self.assertEqual(once(lambda: pp.Proposer(model))["status"], "complete")
        self.assertEqual(q.meta(ap.BACKFILL_DONE)["open_items"], 3)
        self.assertEqual(once(lambda: self.fail("done: never asked again"))["status"], "done")

    def test_a_store_that_cannot_open_raises_its_own_error(self):
        """12-09: an unreachable store raised an AttributeError from ``close`` (the store's
        own error was lost)."""
        from ontology import store as ostore
        from operating import proactive_engine as pe
        from unittest import mock
        (self.dir / "x.sqlite").write_bytes(b"")
        with mock.patch.object(pe, "_connect", side_effect=ostore.StoreError(
                "store_not_whole", "unreachable:OperationalError")):
            with self.assertRaises(ostore.StoreError) as raised:
                pe._Store(self.dir / "x.sqlite", threads=1, file_only=True)
        self.assertEqual(raised.exception.code, "store_not_whole")

    def test_many_people_read_at_once_each_event_decided_once_per_person(self):
        q = self.queue()
        reg = ap.load_registry()
        for people_n in (1, 12, 40):
            with self.subTest(people=people_n):
                with q.conn:
                    q.conn.execute("DELETE FROM meta")
                cands = [pp.Candidate({"event_id": f"ev-{p}-{i}", "event_type":
                                       "message.received", "text": f"Please act {p}/{i}"},
                                      f"owner-{p}", ["customer_po"])
                         for p in range(people_n) for i in range(5)]
                model = Model(by_words)
                got = pp.Proposer(model).decide(q, cands, reg, {}, NOW)
                self.assertEqual((got.people, got.calls, got.decided, got.proposed),
                                 (people_n, people_n, 5 * people_n, 5 * people_n))
                for c in cands:
                    self.assertEqual(set(pp.decided(q, c.event["event_id"])), {c.owner})
                # every person's prompt holds only their own events
                for prompt in model.prompts:
                    owners = set(re.findall(r"Please act (\d+)/", prompt))
                    self.assertEqual(len(owners), 1)

    def test_hourly_cap_is_plumbing_with_an_alarm(self):
        self.order("PO-4512")
        msgs = [self.message(i, f"Please send {i} cases, PO PO-4512.", subject=f"PO {i}")
                for i in range(1, 4)]
        reg = ap.load_registry()
        reg = {**reg, "limits": {**reg["limits"], "per_owner_per_hour": 1}}
        out = self.cycle(msgs, proposer=pp.Proposer(Model(by_words)), registry=reg)
        self.assertEqual(out["prepared"], {"customer_po": 1})
        self.assertEqual(out["limits_hit"], {"per_owner_per_hour": 2})
        (check,) = self.alarms(NOW, "autopilot_limits")
        self.assertEqual((check["state"], check["value"]), ("breach", 2))

    def test_every_event_decided_exactly_once_at_1_10_60_and_paged_in_full(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.order("PO-4512")
                msgs = [self.message(i, f"Please send lot {i:03d} now, PO PO-4512.",
                                     subject=f"PO {i}") for i in range(1, n + 1)]
                model = Model(by_words)
                reg = ap.load_registry()
                reg = {**reg, "limits": {**reg["limits"], "per_owner_per_hour": 1000}}
                out = self.cycle(msgs, proposer=pp.Proposer(model, page_chars=4000),
                                 registry=reg)
                self.assertEqual(out["proposals"]["decided"], n)
                self.assertEqual(out["prepared"], {"customer_po": n})
                asked = [k for p in model.prompts for k, _o, _l in BLOCK.findall(p)]
                self.assertEqual(len(asked), n)              # none lost, none asked twice
                self.assertEqual(out["proposals"]["pages"], len(model.prompts))
                owners = {i["owner"] for i in self.queue().items()}
                self.assertEqual(owners, {OURS_OID})


if __name__ == "__main__":
    unittest.main()
