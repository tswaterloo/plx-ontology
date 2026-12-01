"""The autopilot write path (``operating.autopilot_write``): gate, routine rules, people
exclusion, kill switches, rate limits, idempotency, audit log and undo.

SYNTHETIC items and addresses; fake transports and recorded answers only: nothing here
reaches a network. Evidence label: injected-transport.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest

from integrations.people_exclusion import PeopleExclusion
from operating import autopilot as ap
from operating import autopilot_engine
from operating import autopilot_queue
from operating import autopilot_write as aw
from operating import autopilot_write_adapters as wa

OWNER = "owner@plx.example"
OWNER_OID = "11111111-1111-4111-8111-111111111111"
HIDDEN = "hidden@plx.example"
HIDDEN_OID = "22222222-2222-4222-8222-222222222222"
NOW = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)
ROLE = f"person:{OWNER}"
CLEAN = {"id": "past-fixture", "from": "2026-05-04T07:00:00Z", "until": "2026-07-08T00:00:00Z",
         "evidence": "fixture: days no lane read"}


def admit_judged(state: Path, folder: Path, judged: int = 15, matched: int = 14, *,
                 categories=("approvals", "customer_replies"),
                 at: str = "2026-11-06T15:00:00Z", person: str = OWNER) -> dict:
    """A judged run (``autopilot_judged``) of ``judged`` performed items per category on
    fresh days, ``matched`` of them right, admitted beside the write gate in ``state``."""
    from operating import autopilot_judged as aj
    start = datetime.fromisoformat(at.replace("Z", "+00:00"))
    items = [{"item": f"{c}-{k}", "category": c, "person": person,
              "at": (start + timedelta(minutes=k)).isoformat(), "performed": True,
              "right": k < matched}
             for c in categories for k in range(judged)]
    run = folder / f"judged-{time.monotonic_ns()}.json"
    run.write_text(json.dumps({"schema": aj.RUN_SCHEMA, "source": "fixture set",
                               "measured_on": "2026-11-12", "items": items}))
    return aj.record(run, state, aw.load_rules())


def with_clean(folder: Path) -> dict:
    """The product rules with ``CLEAN`` as their clean window (tuned windows over it out)."""
    raw = json.loads(aw.RULES_FILE.read_text())
    raw["tuned_windows"] = [w for w in raw["tuned_windows"]
                            if not (w["from"] < CLEAN["until"] and CLEAN["from"] < w["until"])]
    raw["clean_windows"] = [CLEAN]
    path = folder / "rules-clean.json"
    path.write_text(json.dumps(raw))
    return aw.load_rules(path)
BC_COMPANY = "33333333-3333-4333-8333-333333333333"
NEW_ID = "44444444-4444-4444-8444-444444444444"


def guard(unavailable: bool = False) -> PeopleExclusion:
    found = PeopleExclusion([HIDDEN_OID])
    if unavailable:
        return PeopleExclusion([])           # no list: unavailable (fail closed)
    found.attach_directory([(OWNER_OID, OWNER, []), (HIDDEN_OID, HIDDEN, [])])
    return found


def mc_item(n: int = 1, *, reason: str = "Launch the nightly lint agent",
            scope: dict | None = None, rec: str = "approve",
            risk: str | None = "low") -> dict:
    scope = {"kind": "launch", "lane": "lint", "promptHash": "ab12"} if scope is None else scope
    return {"item_id": f"it_mc_{n}", "autopilot": "approval_request", "owner": OWNER,
            "title": f"Approval requested for TASK-{n}", "citations": [f"mc://ops/approvals/g{n}@1"],
            "body": {"label": "Approval requested",
                     "happened": {"event_type": "approval.requested", "object_type": "MCApproval",
                                  "fields": {"task_id": f"TASK-{n}", "reason": reason,
                                             "requested_by": "sp_mcp_agent"}},
                     "prepared": {"summary": f"Approval requested for TASK-{n}: {reason}",
                                  "recommendation": rec, "gaps": [],
                                  "action": {"kind": "mc_approval", "gate": f"gate_{n}",
                                             "task_id": f"TASK-{n}",
                                             "requested_by": "sp_mcp_agent", "scope": scope,
                                             "proposal": {"action": reason, "risk": risk}}}}}


def po_item(*, price: bool = False, draft: bool = True) -> dict:
    line = {"lineType": "Item", "lineObjectNumber": "ITEM-1", "quantity": 4}
    if price:
        line["unitPrice"] = "12.50"
    prepared = {"summary": "New PO P-1 from a customer: 1 of 1 lines resolved", "gaps": [],
                "write": {"system": "bc", "operation": "sales_order_create",
                          "payload": {"customerNumber": "C-1", "externalDocumentNumber": "P-1",
                                      "orderDate": "2026-11-12", "salesOrderLines": [line]},
                          "reason": "Customer PO P-1 received by mail; 1 lines read.",
                          "precondition": {"party": "C-1"}}}
    if draft:
        prepared["draft"] = {"channel": "email", "to": [{"address": "buyer@customer.example"}],
                             "subject": "RE: PO P-1", "body": "Thanks, we have PO P-1 with 1 line."}
    return {"item_id": "it_po_1", "autopilot": "customer_po", "owner": OWNER,
            "title": "Customer PO received", "citations": ["graph-mail://x/m1@1"],
            "body": {"label": "Customer PO received",
                     "happened": {"event_type": "message.received", "object_type": "Email",
                                  "sender": "buyer@customer.example", "subject": "PO P-1"},
                     "prepared": prepared}}


class Transport:
    """A fake system: records every request; answers from a script (default 201)."""

    def __init__(self, *answers: tuple[int, dict]) -> None:
        self.calls: list[tuple[dict, str]] = []
        self.answers = list(answers)

    def __call__(self, request, key):
        self.calls.append((dict(request), key))
        return self.answers.pop(0) if self.answers else (201, {})


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.state.mkdir()
        self.mc, self.bc = Transport(), Transport()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def executor(self, env: dict | None = None, *, g=None, rules: Path | None = None,
                 **adapters) -> aw.Executor:
        # the gate writes BC in the sandbox only (BC Production: test_autopilot_write_e2e)
        env = {"PLX_AUTOPILOT_BC_COMPANY_ID": BC_COMPANY,
               "PLX_BC_SANDBOX_ENVIRONMENT": "Sandbox2", **(env or {})}
        found = {**wa.default_adapters(env),
                 "mc_approval": wa.MCApprovalAdapter(self.mc, environ=env),
                 "bc_write": wa.BCAdapter(self.bc, environ=env)}
        found.pop("send_mail")   # a test never reaches the real send path
        found.update(adapters)
        # the model that reads what an unattended message commits: injected (none found
        # unless a test says otherwise, ``commits``)
        return aw.Executor(self.state, environ=env, adapters=found,
                           guard=guard() if g is None else g, rules_path=rules,
                           commits=getattr(self, "commits", lambda text: []))

    def probe_bc(self, env: dict, names: dict, now: datetime = NOW) -> None:
        """A readiness probe on record that found the BC companies ``names`` (id -> BC's
        name) in the executor's environment, with the write role on the token."""
        import base64
        from operating import autopilot_write_readiness as rd
        env = {"PLX_AUTOPILOT_BC_COMPANY_ID": BC_COMPANY,
               "PLX_BC_SANDBOX_ENVIRONMENT": "Sandbox2", **env}
        bearer = "fixture." + base64.urlsafe_b64encode(json.dumps(
            {"roles": [rd.BC_ROLE]}).encode()).decode().rstrip("=") + ".fixture"
        found = rd.probe(self.state, env, now=now, graph_token=lambda: bearer,
                         bc_token=lambda: bearer,
                         bc_get=lambda _url, _bearer: {"value": [
                             {"id": k, "name": v} for k, v in names.items()]})
        rd.record(self.state, found, env)

    def fresh_run(self, judged: int = 15, matched: int = 14, *,
                  start: str = "2026-11-06T07:00:00Z", end: str = "2026-11-10T07:00:00Z",
                  status: str = "complete",
                  workflows=("internal_approval", "customer_order_intake")) -> Path:
        run = Path(self.tmp.name) / f"gen1-until-x{time.monotonic_ns()}"
        (run / "slug").mkdir(parents=True)
        (run / autopilot_engine.GATE_FILE).write_text(json.dumps({"schema": autopilot_engine.GATE_SCHEMA, "roles": {
            ROLE: {"members": [OWNER], "workflows": {
                w: {"judged": judged, "matched": matched} for w in workflows}}}}))
        (run / "slug" / "result.json").write_text(json.dumps(
            {"role": ROLE, "status": status, "window": [start, end]}))
        return run

    def judge(self, judged: int = 15, matched: int = 14, **kw) -> dict:
        return admit_judged(self.state, Path(self.tmp.name), judged, matched, **kw)

    def pass_gate(self, **kw) -> None:
        rules = aw.load_rules()
        out = aw.record_scores(self.fresh_run(**kw), self.state / aw.WRITE_GATE_FILE, rules)
        self.assertIn(ROLE, out["admitted"])
        self.judge()
        aw.sync_gate(aw.Journal(self.state / aw.AUDIT_FILE),
                     aw.WriteGate(self.state / aw.WRITE_GATE_FILE, rules), NOW)

    def opt_in(self, workflow: str = "internal_approval", on: bool = True,
               by: str = OWNER) -> dict:
        rules = aw.load_rules()
        return aw.set_opt_in(aw.Journal(self.state / aw.AUDIT_FILE),
                             aw.WriteGate(self.state / aw.WRITE_GATE_FILE, rules),
                             OWNER, workflow, on, by, NOW)

    def flag(self, *systems: str) -> None:
        """The owner's go-live files (``live-<system>``) in the control directory."""
        folder = aw.control_dir(self.state, {})
        folder.mkdir(parents=True, exist_ok=True)
        for system in systems:
            (folder / aw.LIVE_FLAG.format(system=system)).write_text("")

    def go_live(self, workflows=("internal_approval",)) -> dict:
        """The gate passed, the item's person switched each workflow on themselves and
        the owner placed every system's go-live file."""
        self.pass_gate()
        for w in workflows:
            self.opt_in(w)
        self.flag(*sorted(set(aw.FLAG_SYSTEM.values())))
        return {aw.MASTER_ENV: "1"}


class GateAndFlags(Base):
    def test_ships_off_dry_run_until_gate_and_the_persons_own_switch(self):
        # no gate, no flags: a routine MC launch approval is a dry run with the exact request
        ex = self.executor()
        r = ex.run(mc_item(), NOW)[0]
        self.assertEqual((r["status"], r["reasons"]), ("dry_run", ["gate_not_passed"]))
        self.assertEqual(r["request"]["body"]["decision"], "approved")
        self.assertEqual(r["request"]["body"]["renderedScope"]["kind"], "launch")
        # passed on fresh days: recorded once, the owner told once (that turns nothing on)
        self.pass_gate()
        self.pass_gate()                   # a re-run of the same scores: no second notice
        rows = ex.journal.rows()
        self.assertEqual([n["workflow"] for n in aw.notices(rows)],
                         ["customer_order_intake", "internal_approval"])
        self.assertEqual(sum(r.get("event") == "gate_passed" for r in rows), 2)
        self.assertEqual(ex.run(mc_item(), NOW)[0]["reasons"], ["not_switched_on_by_person"])
        aw.ack_notice(ex.journal, ROLE, "internal_approval", NOW, "operator")
        self.assertEqual(ex.run(mc_item(), NOW)[0]["reasons"], ["not_switched_on_by_person"])
        # the person's own switch without the master switch, then both
        self.opt_in()
        self.assertEqual(self.executor().run(mc_item(), NOW)[0]["reasons"],
                         [f"master_switch_off:{aw.MASTER_ENV}"])
        self.assertEqual(self.mc.calls, [])
        # master switch on, but MC's go-live file is absent: still a dry run per system
        self.flag("bc", "planner")
        r = self.executor({aw.MASTER_ENV: "1"}).run(mc_item(), NOW)[0]
        self.assertEqual((r["status"], r["reasons"]), ("dry_run", ["system_not_live:live-mc"]))
        self.assertEqual(self.mc.calls, [])
        self.flag("mc")
        r = self.executor({aw.MASTER_ENV: "1"}).run(mc_item(), NOW)[0]
        self.assertEqual((r["status"], r["mode"]), ("done", "live"))
        self.assertEqual(len(self.mc.calls), 1)
        # the audit row: what, where, why, citations, result, key; the chain holds
        self.assertEqual((r["kind"], r["system"], r["target"]["gate_id"], r["why"]),
                         ("mc_approval", "mc", "gate_1", "Approval requested"))
        self.assertEqual(r["citations"], ["mc://ops/approvals/g1@1"])
        self.assertIsNone(r["inverse"])
        self.assertIn("4 h", r["undo_note"])
        aw.Journal(self.state / aw.AUDIT_FILE).rows()

    def test_gate_needs_fresh_complete_and_90_on_15(self):
        rules = aw.load_rules()
        path = self.state / aw.WRITE_GATE_FILE
        self.judge()        # the judged scores pass: the replay counts decide here
        out = aw.record_scores(self.fresh_run(start="2026-10-27T07:00:00Z"), path, rules)
        self.assertEqual(out["refused"], {ROLE: "not_held_out"})
        out = aw.record_scores(self.fresh_run(status="partial"), path, rules)
        self.assertEqual(out["refused"], {ROLE: "status:partial"})
        for judged, matched, passes in ((14, 14, False), (15, 13, False), (15, 14, True),
                                        (20, 18, True)):
            aw.record_scores(self.fresh_run(judged, matched), path, rules)
            self.assertEqual(bool(aw.WriteGate(path, rules).passing()), passes, (judged, matched))
        # a gate file edited to an old window is not held out at read time either
        doc = json.loads(path.read_text())
        doc["roles"][ROLE]["parts"][0]["window"][0] = "2026-10-20T07:00:00Z"
        path.write_text(json.dumps(doc))
        self.assertEqual(aw.WriteGate(path, rules).passing(), [])
        # a gate file from before parts: its one window is re-checked the same way
        doc["roles"][ROLE].pop("parts")
        doc["roles"][ROLE]["window"] = ["2026-11-06T07:00:00Z", "2026-11-10T07:00:00Z"]
        path.write_text(json.dumps(doc))
        self.assertEqual(len(aw.WriteGate(path, rules).passing()), 2)
        doc["roles"][ROLE]["window"][0] = "2026-10-20T07:00:00Z"
        path.write_text(json.dumps(doc))
        self.assertEqual(aw.WriteGate(path, rules).passing(), [])

    def test_past_days_never_tuned_on_count_like_fresh_days(self):
        """A window
        touching tuned days never counts; the rules' windows are re-checked at every read."""
        rules = with_clean(Path(self.tmp.name))
        self.judge()
        path = self.state / aw.WRITE_GATE_FILE
        flow = "internal_approval"

        def counted():
            got = aw.gate_counts(self.state, rules).get(ROLE)
            return got and (got["workflows"][flow]["judged"], got["workflows"][flow]["matched"])

        june = dict(start="2026-06-08T07:00:00Z", end="2026-06-15T07:00:00Z")
        self.assertEqual(aw.record_scores(self.fresh_run(10, 10, **june), path, rules),
                         {"admitted": [ROLE], "refused": {}})
        self.assertEqual(counted(), (10, 10))
        self.assertEqual(aw.WriteGate(path, rules).passing(), [])       # 10 < 15
        # fresh items add to the past ones: 16 judged, 15 right passes
        aw.record_scores(self.fresh_run(6, 5), path, rules)
        self.assertEqual(counted(), (16, 15))
        self.assertIn((ROLE, flow), aw.WriteGate(path, rules).passing())
        c = aw.countdown(aw.gate_counts(self.state, rules)[ROLE], flow, rules)
        self.assertEqual([(p["kind"], p["judged"], p["matched"]) for p in c["parts"]],
                         [("historical", 10, 10), ("fresh", 6, 5)])
        self.assertTrue(c["passes"])
        # a later run over the same fresh days replaces that part; days never count twice
        aw.record_scores(self.fresh_run(8, 6, end="2026-11-12T07:00:00Z"), path, rules)
        self.assertEqual(counted(), (18, 16))
        self.assertEqual(aw.WriteGate(path, rules).passing(), [])       # 88.9%
        aw.record_scores(self.fresh_run(10, 10, **june), path, rules)  # same June rerun
        self.assertEqual(counted(), (18, 16))
        # windows that touch tuned days are refused, the counts kept
        for start, end in (("2026-07-01T07:00:00Z", "2026-07-09T07:00:00Z"),
                           ("2026-10-27T07:00:00Z", "2026-11-01T07:00:00Z"),
                           ("2026-11-05T07:00:00Z", "2026-11-08T07:00:00Z")):
            out = aw.record_scores(self.fresh_run(50, 50, start=start, end=end), path, rules)
            self.assertEqual(out["refused"], {ROLE: "not_held_out"}, start)
        self.assertEqual(counted(), (18, 16))
        # rules that no longer hold the past window out: its items stop counting at once
        narrowed = {**rules, "clean_windows": []}
        self.assertEqual(aw.gate_counts(self.state, narrowed)[ROLE]["workflows"][flow],
                         {"judged": 8, "matched": 6})
        # a hand-edited file whose parts overlap would count days twice: nothing passes
        doc = json.loads(path.read_text())
        doc["roles"][ROLE]["parts"].append(dict(doc["roles"][ROLE]["parts"][-1]))
        path.write_text(json.dumps(doc))
        self.assertEqual(aw.gate_counts(self.state, rules), {})
        self.assertEqual(aw.WriteGate(path, rules).roles, {})

    def test_rules_refuse_a_past_window_that_was_tuned_on(self):
        raw = json.loads(aw.RULES_FILE.read_text())
        clean = CLEAN
        for bad in ({**clean, "until": "2026-08-01T00:00:00Z"},          # into tuned days
                    {**clean, "from": "2026-11-01T00:00:00Z", "until": "2026-11-20T00:00:00Z"},
                    {**clean, "evidence": " "},
                    {**clean, "from": clean["until"], "until": clean["from"]}):
            path = Path(self.tmp.name) / "rules.json"
            path.write_text(json.dumps({**raw, "clean_windows": [bad]}))
            with self.assertRaises(aw.RulesInvalid, msg=bad):
                aw.load_rules(path)

    def test_lost_gate_stops_live_at_once(self):
        env = self.go_live()
        aw.record_scores(self.fresh_run(15, 10), self.state / aw.WRITE_GATE_FILE,
                         aw.load_rules())
        aw.sync_gate(aw.Journal(self.state / aw.AUDIT_FILE),
                     aw.WriteGate(self.state / aw.WRITE_GATE_FILE, aw.load_rules()), NOW)
        r = self.executor(env).run(mc_item(), NOW)[0]
        self.assertEqual((r["status"], r["reasons"]), ("dry_run", ["gate_not_passed"]))
        # passing again needs the person to switch it on again
        self.pass_gate()
        self.assertEqual(self.executor(env).run(mc_item(), NOW)[0]["reasons"],
                         ["opt_in_suspended:below_bar"])
        self.assertEqual(self.mc.calls, [])

    def test_a_persons_own_failing_judged_score_stops_the_executor_by_id_or_address(self):
        """Everyone's judged score passes, the item's person's own does not: the executor
        performs nothing for them, whether their own score is on record under their
        address or only under their directory id (the guard maps one to the other)."""
        from operating import autopilot_judged as aj
        for key in ("person", "person_id"):
            self.tearDown()
            self.setUp()                                # each case from a fresh state
            env = self.go_live()
            self.assertEqual(self.executor(env).run(mc_item(1), NOW)[0]["status"], "done")
            own = {"person": "", "person_id": ""}
            own[key] = OWNER if key == "person" else OWNER_OID
            rows = [{"item": f"b{k}", "category": "approvals", "person": "b@plx.example",
                     "at": f"2026-11-09T15:{k:02d}:00Z", "performed": True, "right": True}
                    for k in range(40)] + \
                   [{"item": f"o{k}", "category": "approvals", **own,
                     "at": f"2026-11-09T16:{k:02d}:00Z", "performed": True, "right": k < 10}
                    for k in range(15)]                 # everyone 50/55 passes, own 10/15
            run = Path(self.tmp.name) / f"own-{key}.json"
            run.write_text(json.dumps({"schema": aj.RUN_SCHEMA, "source": "fixture",
                                       "measured_on": "2026-11-12", "items": rows}))
            (self.state / aj.JUDGED_FILE).unlink()
            aj.record(run, self.state, aw.load_rules())
            r = self.executor(env).run(mc_item(2), NOW)[0]
            self.assertEqual((r["status"], r["reasons"]), ("dry_run", ["gate_not_passed"]), key)
            self.assertEqual(len(self.mc.calls), 1, key)

    def test_invalid_or_looser_rules_refuse_everything(self):
        env = self.go_live()
        loose = json.loads(aw.RULES_FILE.read_text())
        loose["gate"]["min_judged"] = 5
        path = Path(self.tmp.name) / "rules.json"
        path.write_text(json.dumps(loose))
        r = self.executor(env, rules=path).run(mc_item(), NOW)[0]
        self.assertEqual(r["status"], "refused")
        self.assertTrue(r["reasons"][0].startswith("rules_invalid"))
        loose["gate"]["min_judged"] = 15
        loose["actions"]["mc_approval"]["deny_term_classes"].append("nonexistent")
        path.write_text(json.dumps(loose))
        self.assertEqual(self.executor(env, rules=path).run(mc_item(), NOW)[0]["status"],
                         "refused")
        self.assertEqual(self.mc.calls, [])


class PersonOptIn(Base):
    """Each person switches their own autopilot workflows on;
    nothing is on by default and nobody, the owner included, switches it on for them."""

    OTHER = "boss@plx.example"

    def test_nothing_acts_without_the_persons_own_switch(self):
        self.pass_gate()
        journal = aw.Journal(self.state / aw.AUDIT_FILE)
        aw.ack_notice(journal, ROLE, "internal_approval", NOW, "owner")
        # every retired owner path at once: the old per-role live flag in the environment
        # and in its file, the owner told of the pass, the master switch on
        (self.state / "autopilot-writes-live.json").write_text(
            json.dumps({"live": [f"{ROLE}:internal_approval"]}))
        env = {aw.MASTER_ENV: "1", "PLX_AUTOPILOT_WRITES_LIVE": f"{ROLE}:internal_approval"}
        ex = self.executor(env)
        self.flag("mc")             # the owner's go-live file turns nobody's workflow on
        self.assertEqual(ex.live_kinds(mc_item()), [])
        r = ex.run(mc_item(), NOW)[0]
        self.assertEqual((r["status"], r["reasons"]), ("dry_run", ["not_switched_on_by_person"]))
        # the owner (anyone but the person) cannot switch it on for them
        with self.assertRaises(PermissionError):
            self.opt_in(by=self.OTHER)
        # nor does a row written for them count, nor someone else's own switch
        with journal.locked() as held:
            held.append({"event": "opt_in", "person": OWNER, "workflow": "internal_approval",
                         "on": True, "at": "2026-11-12T15:00:00Z", "by": self.OTHER})
            held.append({"event": "opt_in", "person": self.OTHER,
                         "workflow": "internal_approval", "on": True,
                         "at": "2026-11-12T15:00:00Z", "by": self.OTHER})
        self.assertEqual(ex.run(mc_item(2), NOW)[0]["reasons"], ["not_switched_on_by_person"])
        # a workflow that has not passed for the person cannot be switched on at all
        with self.assertRaises(ValueError):
            self.opt_in("supplier_eta_receiving")
        self.assertEqual(self.mc.calls, [])
        # the person's own switch: it acts (once), and only while they have not paused
        self.opt_in()
        self.assertEqual(ex.live_kinds(mc_item(3)), ["mc_approval"])
        aw.set_paused(journal, OWNER, True, OWNER, NOW)
        self.assertEqual(ex.live_kinds(mc_item(3)), [])
        self.assertEqual(ex.run(mc_item(3), NOW)[0]["reasons"], ["paused_by_person"])
        with self.assertRaises(PermissionError):
            aw.set_paused(journal, OWNER, False, self.OTHER, NOW)
        aw.set_paused(journal, OWNER, False, OWNER, NOW)
        self.assertEqual(ex.run(mc_item(4), NOW)[0]["status"], "done")
        # without the master switch nothing goes live, opt-in or not
        self.assertEqual(self.executor().run(mc_item(5), NOW)[0]["reasons"],
                         [f"master_switch_off:{aw.MASTER_ENV}"])
        # switched off again by the person: back to a dry run
        self.opt_in(on=False)
        self.assertEqual(ex.run(mc_item(6), NOW)[0]["reasons"], ["not_switched_on_by_person"])
        self.assertEqual(len(self.mc.calls), 1)

    def test_an_opt_in_does_not_survive_a_gate_drop(self):
        env = self.go_live()
        rules = aw.load_rules()
        gate_path = self.state / aw.WRITE_GATE_FILE
        # the score falls to 10 of 15: the opt-in is suspended at once, saying why
        aw.record_scores(self.fresh_run(15, 10), gate_path, rules)
        aw.sync_gate(aw.Journal(self.state / aw.AUDIT_FILE), aw.WriteGate(gate_path, rules), NOW)
        rows = aw.Journal(self.state / aw.AUDIT_FILE).rows()
        held = [r for r in rows if r.get("event") == "opt_in_suspended"]
        self.assertEqual(len(held), 1)
        self.assertEqual((held[0]["person"], held[0]["workflow"], held[0]["by"]),
                         (OWNER, "internal_approval", "autopilot"))
        self.assertEqual({k: held[0]["why"][k] for k in ("reason", "judged", "matched",
                                                         "percent", "need_judged",
                                                         "need_percent")},
                         {"reason": "below_bar", "judged": 15, "matched": 10,
                          "percent": "66.7", "need_judged": 15, "need_percent": "90.0"})
        self.assertEqual(aw.opt_ins(rows)[(OWNER, "internal_approval")]["on"], False)
        self.assertEqual(self.executor(env).run(mc_item(), NOW)[0]["reasons"],
                         ["gate_not_passed"])
        # the gate passes again: the opt-in stays suspended until the person switches it on
        self.pass_gate()
        r = self.executor(env).run(mc_item(), NOW)[0]
        self.assertEqual((r["status"], r["reasons"]), ("dry_run", ["opt_in_suspended:below_bar"]))
        found = aw.status(self.state, env)
        self.assertEqual((found["opted_in"], found["suspended"]), (0, 1))
        self.assertEqual(self.mc.calls, [])
        # a drop nobody scored (the gate file itself changed): the next run suspends it,
        # and the pass coming back does not bring it back
        self.opt_in()
        good = gate_path.read_text()
        doc = json.loads(good)
        for part in doc["roles"][ROLE]["parts"]:
            part["workflows"]["internal_approval"] = {"judged": 15, "matched": 13}
        gate_path.write_text(json.dumps(doc))
        self.assertEqual(self.executor(env).run(mc_item(2), NOW)[0]["reasons"],
                         ["gate_not_passed"])
        gate_path.write_text(good)
        self.assertEqual(self.executor(env).run(mc_item(2), NOW)[0]["reasons"],
                         ["opt_in_suspended:below_bar"])
        self.assertEqual(self.mc.calls, [])
        self.opt_in()
        self.assertEqual(self.executor(env).run(mc_item(2), NOW)[0]["status"], "done")

    def test_an_unreadable_gate_refuses_live_but_suspends_no_opt_in(self):
        env = self.go_live()
        gate_path = self.state / aw.WRITE_GATE_FILE
        good = gate_path.read_text()
        for broken in ("{", None):          # half-written, then missing (a restore)
            if broken is None:
                gate_path.unlink()
            else:
                gate_path.write_text(broken)
            self.assertEqual(self.executor(env).run(mc_item(3), NOW)[0]["reasons"],
                             ["gate_not_passed"])
            rows = aw.Journal(self.state / aw.AUDIT_FILE).rows()
            self.assertFalse([r for r in rows if r.get("event") == "opt_in_suspended"])
            self.assertTrue(aw.opt_ins(rows)[(OWNER, "internal_approval")]["on"])
        self.assertEqual(self.mc.calls, [])
        gate_path.write_text(good)          # read again: the person's opt-in still holds
        self.assertEqual(self.executor(env).run(mc_item(3), NOW)[0]["status"], "done")

    def test_the_audit_trail_says_who_switched_what_on_and_when(self):
        self.pass_gate()
        journal = aw.Journal(self.state / aw.AUDIT_FILE)
        rules = aw.load_rules()
        gate = aw.WriteGate(self.state / aw.WRITE_GATE_FILE, rules)
        later = NOW + timedelta(hours=2)
        aw.set_opt_in(journal, gate, OWNER.upper(), "internal_approval", True, OWNER, NOW)
        aw.set_paused(journal, OWNER, True, OWNER, NOW + timedelta(hours=1))
        aw.set_opt_in(journal, gate, OWNER, "internal_approval", False, OWNER, later)
        rows = journal.rows()      # re-checks the hash chain
        trail = [(r["event"], r["person"], r["by"], r.get("workflow"), r.get("on"),
                  r.get("paused"), r["at"]) for r in rows if r["event"] in aw.OPT_IN_EVENTS]
        self.assertEqual(trail, [
            ("opt_in", OWNER, OWNER, "internal_approval", True, None, "2026-11-12T15:00:00Z"),
            ("opt_in_paused", OWNER, OWNER, None, None, True, "2026-11-12T16:00:00Z"),
            ("opt_in", OWNER, OWNER, "internal_approval", False, None, "2026-11-12T17:00:00Z")])
        on = next(r for r in rows if r["event"] == "opt_in")
        self.assertEqual((on["roles"], on["scores"]),
                         ([ROLE], {ROLE: {"judged": 15, "matched": 14}}))
        # a refused switch leaves no row
        with self.assertRaises(PermissionError):
            aw.set_opt_in(journal, gate, OWNER, "internal_approval", True, "x@plx.example", later)
        self.assertEqual(len(journal.rows()), len(rows))


class Routine(Base):
    def status_of(self, item, env=None, **kw):
        return [(r["status"], r.get("reasons")) for r in self.executor(env, **kw).run(item, NOW)]

    def test_mc_only_launch_with_precedent_and_no_sensitive_terms(self):
        env = self.go_live()
        cases = {
            "money": mc_item(2, reason="Approve the vendor payment run"),
            "permission": mc_item(3, reason="Grant admin access to the agent"),
            "migration": mc_item(4, reason="Run the schema migration"),
            "production": mc_item(5, reason="Deploy the fix"),
            "merge_scope": mc_item(6, scope={"kind": "merge", "repo": "a/b", "pr": 1}),
            "no_scope": mc_item(7, scope={}),
            "no_precedent": mc_item(8, rec="review"),
            "new_vendor": mc_item(9, reason="Set up a new vendor in the books"),
            "high_risk": mc_item(11, risk="high"),
            "critical_risk": mc_item(12, risk="critical"),
            "risk_unstated": mc_item(13, risk=None),
        }
        for name, item in cases.items():
            (status, reasons), = self.status_of(item, env)
            self.assertEqual(status, "not_routine", name)
            if name.endswith("_risk") or name == "risk_unstated":
                self.assertTrue(any(str(r).startswith("mc_risk_not_routine") for r in reasons),
                                (name, reasons))
        self.assertEqual(self.mc.calls, [])
        self.assertEqual(self.status_of(mc_item(10), env)[0][0], "done")
        self.assertEqual(self.status_of(mc_item(14, risk="medium"), env)[0][0], "done")

    def test_money_price_unknown_ops_and_contested_never_routine(self):
        env = self.go_live(("customer_order_intake",))
        (status, reasons), = self.status_of(po_item(price=True, draft=False), env)
        self.assertEqual(status, "not_routine")
        self.assertIn("field:unitPrice", reasons)
        sage = po_item(draft=False)
        sage["body"]["prepared"]["write"] = {"system": "sage", "operation": "invoice_entry",
                                             "payload": {"batch": "B1"}, "reason": "x"}
        self.assertEqual(self.status_of(sage, env)[0][1][0], "operation_not_routine:invoice_entry")
        odd = po_item(draft=False)
        odd["body"]["prepared"]["write"]["system"] = "ledger"
        self.assertEqual(self.status_of(odd, env)[0][0], "refused")
        gaps = po_item(draft=False)
        gaps["body"]["prepared"]["gaps"] = ["lines_from_po_document"]
        self.assertIn("incomplete:gaps", self.status_of(gaps, env)[0][1])
        rules = json.loads(aw.RULES_FILE.read_text())
        rules["contested_workflows"] = ["customer_order_intake"]
        path = Path(self.tmp.name) / "rules.json"
        path.write_text(json.dumps(rules))
        self.assertIn("contested_workflow",
                      self.status_of(po_item(draft=False), env, rules=path)[0][1])
        self.assertEqual(self.bc.calls, [])

    def test_mail_to_a_new_domain_or_too_many_is_not_routine(self):
        env = self.go_live(("customer_order_intake",))
        item = po_item()
        item["body"]["prepared"]["write"] = None
        item["body"]["prepared"]["draft"]["to"] = [{"address": "someone@elsewhere.example"}]
        self.assertEqual(self.status_of(item, env)[0], ("not_routine", ["unknown_domain"]))
        item["body"]["prepared"]["draft"]["to"] = [
            {"address": f"p{n}@customer.example"} for n in range(5)]
        self.assertNotEqual(self.status_of(item, env)[0][0], "not_routine")
        item["body"]["prepared"]["draft"]["to"] = [
            {"address": f"p{n}@customer.example"} for n in range(11)]
        self.assertEqual(self.status_of(item, env)[0], ("not_routine", ["recipients:11"]))

    def test_a_draft_with_a_blank_for_the_person_is_never_sent_by_itself(self):
        """A reply drafted with a [blank] only the person can fill (the Assist drafter's
        rule) waits for their click; replay 11-21: an unfilled bracket was graded wrong."""
        env = self.go_live(("customer_order_intake",))
        item = po_item()
        item["body"]["prepared"]["write"] = None
        item["body"]["prepared"]["draft"]["body"] = "Hi, it ships on [date you confirm]."
        self.assertEqual(self.status_of(item, env)[0], ("not_routine", ["incomplete:placeholder"]))
        item["body"]["prepared"]["draft"]["body"] = "Hi, it ships on Friday."
        self.assertNotEqual(self.status_of(item, env)[0][0], "not_routine")

    def test_a_blank_holds_back_every_kind_and_a_mail_tag_holds_back_none(self):
        """The drafter's blank shape ([ship date], [yes or no]) holds back a send, an MC
        task note, a Planner, BC or Portal entry alike; a mail tag ("[EXTERNAL]"), a
        footnote, an address, a link or an inline image in the text is no blank."""
        rules = aw.load_rules()
        item = {"title": "", "body": {"prepared": {}, "happened": {"sender": "a@customer.example"}}}
        blank = "Ships on [ship date], confirm [yes or no]"
        actions = [
            {"kind": "send_mail", "payload": {"to": ["a@customer.example"], "subject": "Re: lot",
                                              "body": blank}},
            {"kind": "send_teams", "payload": {"body": blank}},
            {"kind": "mc_task", "operation": "task_note", "payload": {"note": blank}},
            {"kind": "planner_write", "operation": "task_create", "payload": {"title": blank}},
            {"kind": "bc_write", "operation": "sales_order_comment",
             "precondition": {"document": "x"}, "payload": {"comment": blank}},
            {"kind": "portal_write", "operation": "activity.note", "payload": {"note": blank}},
        ]
        for action in actions:
            self.assertIn("incomplete:placeholder", aw.routine(rules, item, action, "x"),
                          action["kind"])
            clean = json.loads(json.dumps(action).replace(blank, "Ships on Friday"))
            self.assertNotIn("incomplete:placeholder", aw.routine(rules, item, clean, "x"),
                             action["kind"])
        # a draft a check flagged is never routine: the person reads it, Auto does not send it
        action = actions[0]
        flagged = {"title": "", "body": {"prepared": {"warning": "Check before sending"},
                                         "happened": {"sender": "a@customer.example"}}}
        self.assertIn("incomplete:flagged", aw.routine(rules, flagged, action, "x"))
        self.assertNotIn("incomplete:flagged", aw.routine(rules, item, action, "x"))
        for text in ("[EXTERNAL] Re: lot 2231", "Re: [External] lot", "see [1]", "[SPAM] offer",
                     "[cid:image001.png@01DA]", "[mailto:a@customer.example]",
                     "[https://portal.example/x]", "[image: logo]", "[a@customer.example]"):
            self.assertEqual(aw.placeholders(text), [], text)
        self.assertEqual(aw.placeholders("on [Ship date] and [qty]"), ["Ship date", "qty"])
        # replay 11-21: a nine-word choice left in brackets is still a blank
        self.assertEqual(len(aw.placeholders(
            "[go ahead with raised test limits or lighter test]")), 1)

    def test_unknown_prepared_shape_is_refused(self):
        env = self.go_live()
        item = mc_item()
        item["body"]["prepared"]["action"]["kind"] = "wire_funds"
        self.assertEqual(self.status_of(item, env)[0],
                         ("refused", ["unknown_action:wire_funds"]))
        stray = mc_item()
        stray["autopilot"] = "not_in_registry"
        self.assertEqual(self.status_of(stray, env)[0],
                         ("refused", ["unknown_autopilot"]))
        empty = mc_item()
        empty["body"]["prepared"] = {}
        self.assertEqual(self.status_of(empty)[0], ("refused", ["no_action"]))


class Safety(Base):
    def test_excluded_people_and_unavailable_guard(self):
        env = self.go_live(("customer_order_intake",))
        item = po_item(draft=False)
        item["body"]["prepared"]["write"]["reason"] = f"Asked by {HIDDEN}"
        self.assertEqual(self.executor(env).run(item, NOW)[0]["reasons"], ["person_excluded"])
        hidden_owner = mc_item()
        hidden_owner["owner"] = HIDDEN
        self.assertEqual(self.executor(env).run(hidden_owner, NOW)[0]["reasons"],
                         ["owner_not_cleared"])
        unknown_colleague = mc_item()
        unknown_colleague["body"]["prepared"]["action"]["requested_by"] = "nobody@plx.example"
        self.assertEqual(self.executor(env).run(unknown_colleague, NOW)[0]["reasons"],
                         ["person_undecided"])
        self.assertEqual(self.executor(env, g=guard(unavailable=True)).run(mc_item(), NOW)[0]
                         ["reasons"], ["exclusion_unavailable"])
        self.assertEqual((self.mc.calls, self.bc.calls), ([], []))

    def test_global_and_workflow_kill_switches(self):
        env = self.go_live()
        (self.state / aw.KILL_FILE).touch()
        self.assertEqual(self.executor(env).run(mc_item(), NOW)[0]["status"], "killed")
        (self.state / aw.KILL_FILE).unlink()
        self.assertEqual(self.executor({**env, autopilot_queue.KILL_ENV: "1"}).run(mc_item(), NOW)[0]
                         ["status"], "killed")
        off = {**env, aw.WORKFLOW_KILL_ENV: "internal_approval"}
        self.assertEqual(self.executor(off).run(mc_item(), NOW)[0]["reasons"],
                         ["workflow_kill_switch"])
        (self.state / aw.WORKFLOW_KILL_FILE).write_text("{not json")
        r = self.executor(env).run(mc_item(), NOW)[0]
        self.assertEqual((r["status"], r["reasons"]), ("killed", ["workflow_kill_file_unreadable"]))
        self.assertEqual(self.mc.calls, [])

    def test_rate_limit_per_workflow_and_cardinality(self):
        env = self.go_live()
        ex = self.executor(env)
        statuses = [ex.run(mc_item(n), NOW)[0]["status"] for n in range(1, 8)]
        self.assertEqual(statuses, ["done"] * 5 + ["rate_limited"] * 2)
        # an hour later the window moved (5 in any rolling hour); the day cap (20) holds
        later = [ex.run(mc_item(n), NOW + timedelta(hours=1, minutes=13 * (n - 8)))[0]
                 ["status"] for n in range(8, 30)]
        self.assertEqual(later.count("done"), 15)
        self.assertEqual(len(self.mc.calls), 20)
        # N = 1 / 10 / 60 with a high cap: every item once, none lost or doubled
        rules = json.loads(aw.RULES_FILE.read_text())
        rules["rate_limits"] = {"per_hour": 1000, "per_day": 1000, "workflows": {}}
        for n_items in (1, 10, 60):
            self.tearDown()
            self.setUp()
            path = Path(self.tmp.name) / "rules.json"
            path.write_text(json.dumps(rules))
            env = self.go_live()
            ex = self.executor(env, rules=path)
            began = time.monotonic()
            first = [ex.run(mc_item(n), NOW)[0] for n in range(n_items)]
            self.assertEqual({r["status"] for r in first}, {"done"}, first[0].get("reasons"))
            done = [r["status"] for r in first]
            done += [ex.run(mc_item(n), NOW)[0]["status"] for n in range(n_items)]
            self.assertLess(time.monotonic() - began, 20)
            self.assertEqual(done, ["done"] * n_items + ["duplicate"] * n_items)
            self.assertEqual(sorted(c[0]["body"]["gateId"] for c in self.mc.calls),
                             sorted(f"gate_{n}" for n in range(n_items)))

    def test_unknown_outcome_blocks_repeat_until_reconciled(self):
        env = self.go_live()
        self.mc.answers = [(503, {})]
        ex = self.executor(env)
        self.assertEqual(ex.run(mc_item(), NOW)[0]["status"], "unknown")
        again = ex.run(mc_item(), NOW)[0]
        self.assertEqual((again["status"], again["reasons"]), ("duplicate", ["already:unknown"]))
        ex.reconcile(again["key"], "done", "a person", NOW)
        self.assertEqual(ex.run(mc_item(), NOW)[0]["reasons"], ["already:done"])
        self.assertEqual(len(self.mc.calls), 1)
        # a definite refusal is settled too (a changed payload is a new key)
        self.mc.answers = [(403, {"code": "separation_of_duties"})]
        self.assertEqual(ex.run(mc_item(2), NOW)[0]["status"], "failed")
        self.assertEqual(ex.run(mc_item(2), NOW)[0]["status"], "duplicate")

    def test_entry_then_message_stops_when_entry_fails_and_undo(self):
        # an order entry carries quantities: only a person's confirmed accept writes it
        env = {**self.go_live(("customer_order_intake",)), aw.APPROVED_ENV: "bc_write,send_mail"}
        approve = aw.Approval(by=(OWNER, OWNER_OID), confirmed_live=True)
        mail = Transport()
        sender = _Sender(mail)
        adapters = {"send_mail": wa.MailAdapter(sender, environ=env)}
        self.bc.answers = [(400, {"code": "BadRequest"})]
        out = self.executor(env, **adapters).run(po_item(), NOW, approve)
        self.assertEqual([r["kind"] for r in out], ["bc_write"])
        self.assertEqual(out[0]["status"], "failed")
        self.assertEqual(mail.calls, [])
        # a created order: done, the inverse recorded, undone once
        item = po_item()
        item["item_id"] = "it_po_2"
        self.bc.answers = [(201, {"id": NEW_ID, "@odata.etag": "W/\"1\""}), (204, {})]
        out = self.executor(env, **adapters).run(item, NOW, approve)
        self.assertEqual([(r["kind"], r["status"]) for r in out],
                         [("bc_write", "done"), ("send_mail", "done")])
        self.assertEqual(out[0]["request"]["method"], "POST")
        self.assertEqual(out[0]["request"]["body"]["salesOrderLines"][0]["quantity"], "4")
        self.assertEqual(out[0]["inverse"]["method"], "DELETE")
        ex = self.executor(env, **adapters)
        undone = ex.undo(out[0]["key"], NOW)
        self.assertEqual(undone["status"], "done")
        self.assertEqual(self.bc.calls[-1][0]["method"], "DELETE")
        self.assertTrue(self.bc.calls[-1][0]["url"].endswith(f"({NEW_ID})"))
        with self.assertRaises(ValueError):
            ex.undo(out[0]["key"], NOW)
        with self.assertRaises(ValueError):         # a sent email has no undo
            ex.undo(out[1]["key"], NOW)
        self.assertEqual(len(mail.calls), 1)

    def test_a_resumed_item_skips_its_done_entry_and_sends_the_rest_once(self):
        """ACT-003: the entry done, the message unavailable (no mail adapter yet): run
        again with the adapter, only the message goes, once; a third run sends nothing (a
        person's confirmed accept: an order entry carries quantities)."""
        env = {**self.go_live(("customer_order_intake",)), aw.APPROVED_ENV: "bc_write,send_mail"}
        approve = aw.Approval(by=(OWNER, OWNER_OID), confirmed_live=True)
        mail = Transport()
        self.bc.answers = [(201, {"id": NEW_ID, "@odata.etag": "W/\"1\""})]
        first = self.executor(env).run(po_item(), NOW, approve)
        self.assertEqual([(r["kind"], r["status"]) for r in first],
                         [("bc_write", "done"), ("send_mail", "unavailable")])
        ex = self.executor(env, send_mail=wa.MailAdapter(_Sender(mail), environ=env))
        again = ex.run(po_item(), NOW, approve)
        self.assertEqual([(r["kind"], r["status"]) for r in again],
                         [("bc_write", "duplicate"), ("send_mail", "done")])
        third = ex.run(po_item(), NOW, approve)
        self.assertEqual([r["status"] for r in third], ["duplicate", "duplicate"])
        self.assertEqual((len(self.bc.calls), len(mail.calls)), (1, 1))

    def test_a_message_after_an_entry_that_was_only_a_dry_run_never_goes_out(self):
        """ACT-002: only mail opened to approved writes, the BC entry a dry run: its
        confirmation is a dry run too, nothing dispatched; both opened: both go."""
        mail = Transport()
        approve = aw.Approval(by=(OWNER, OWNER_OID), confirmed_live=True)
        for n, opened in enumerate(("send_mail", "send_mail,mc_approval")):
            env = {aw.APPROVED_ENV: opened}
            item = po_item()
            item["item_id"] = f"it_po_dry_{n}"
            ex = self.executor(env, send_mail=wa.MailAdapter(_Sender(mail), environ=env))
            # the page's preview agrees: nothing of this item would go live
            self.assertEqual(ex.live_kinds(item), [])
            out = ex.run(item, NOW, approve)
            with self.subTest(opened=opened):
                self.assertEqual([(r["kind"], r["status"]) for r in out],
                                 [("bc_write", "dry_run"), ("send_mail", "dry_run")])
                self.assertEqual(out[0]["reasons"][0], "approved_writes_off:bc_write")
                self.assertEqual(out[1]["reasons"], ["earlier_action_dry_run:bc_write"])
                self.assertIsNone(out[1]["live_by"])
        self.assertEqual((mail.calls, self.bc.calls), ([], []))
        self.assertFalse(any(r.get("event") == "attempt"
                             for r in aw.Journal(self.state / aw.AUDIT_FILE).rows()))
        # the control: both kinds opened, the entry is made and then confirmed
        env = {aw.APPROVED_ENV: "bc_write,send_mail"}
        self.bc.answers = [(201, {"id": NEW_ID, "@odata.etag": "W/\"1\""})]
        ex = self.executor(env, send_mail=wa.MailAdapter(_Sender(mail), environ=env))
        self.assertEqual(ex.live_kinds(po_item()), ["bc_write", "send_mail"])
        out = ex.run(po_item(), NOW, approve)
        self.assertEqual([(r["kind"], r["status"]) for r in out],
                         [("bc_write", "done"), ("send_mail", "done")])
        self.assertEqual((len(self.bc.calls), len(mail.calls)), (1, 1))

    def test_a_kill_switch_thrown_mid_item_stops_what_comes_after(self):
        """ACT-004: the kill file appears while the item runs: after its first action
        (the next one is killed) or after an action was checked but before its attempt
        row (that action is killed, nothing sent)."""
        env = {**self.go_live(("customer_order_intake",)),
               "PLX_AUTOPILOT_BC_COMPANY_ID": BC_COMPANY,
               "PLX_BC_SANDBOX_ENVIRONMENT": "Sandbox2", aw.APPROVED_ENV: "bc_write,send_mail"}
        approve = aw.Approval(by=(OWNER, OWNER_OID), confirmed_live=True)
        mail = Transport()
        state = self.state

        class KillOnPost(Transport):
            def __call__(self, request, key):
                (state / aw.KILL_FILE).write_text("stop", "utf-8")
                return super().__call__(request, key)

        bc = KillOnPost((201, {"id": NEW_ID, "@odata.etag": "W/\"1\""}))
        out = self.executor(env, bc_write=wa.BCAdapter(bc, environ=env),
                            send_mail=wa.MailAdapter(_Sender(mail), environ=env)
                            ).run(po_item(), NOW, approve)
        self.assertEqual([(r["kind"], r["status"]) for r in out],
                         [("bc_write", "done"), ("send_mail", "killed")])
        self.assertEqual(out[1]["reasons"], ["global_kill_switch"])
        self.assertEqual((len(bc.calls), mail.calls), (1, []))
        (state / aw.KILL_FILE).unlink()

        class KillWhenChecked(wa.MailAdapter):
            def unavailable(self):
                (state / aw.WORKFLOW_KILL_FILE).write_text(json.dumps(
                    {"workflows": ["customer_order_intake"]}), "utf-8")
                return super().unavailable()

        item = po_item(draft=True)
        item["item_id"] = "it_po_kill_2"
        self.bc.answers = [(201, {"id": NEW_ID, "@odata.etag": "W/\"1\""})]
        out = self.executor(env, send_mail=KillWhenChecked(_Sender(mail), environ=env)
                            ).run(item, NOW, approve)
        self.assertEqual([(r["kind"], r["status"]) for r in out],
                         [("bc_write", "done"), ("send_mail", "killed")])
        self.assertEqual(out[1]["reasons"], ["workflow_kill_switch"])
        self.assertEqual(mail.calls, [])
        attempts = [r for r in aw.Journal(self.state / aw.AUDIT_FILE).rows()
                    if r.get("event") == "attempt"]
        self.assertEqual([r["kind"] for r in attempts], ["bc_write", "bc_write"])

    def test_unavailable_adapters_never_attempt(self):
        env = self.go_live()
        ex = self.executor(env, mc_approval=wa.MCApprovalAdapter(None, environ=env))
        r = ex.run(mc_item(), NOW)[0]
        self.assertEqual(r["status"], "unavailable")
        self.assertIn("approval.decide", r["reasons"][0])
        self.assertFalse(any(row.get("event") == "attempt" for row in ex.journal.rows()))
        status = aw.status(self.state, {})
        states = {a["kind"]: a["state"] for a in status["adapters"]}
        self.assertEqual(states["send_mail"], "ready")
        for kind in ("mc_approval", "bc_write", "sage_write", "portal_write",
                     "filemaker_write", "send_teams"):
            self.assertTrue(states[kind].startswith("unavailable: "), kind)
        self.assertFalse(status["master_switch"])
        self.assertEqual(status["writes"], 0)
        # the live check's spec holds on the real status output
        from tests.spec_verdict import spec_of, verdict
        doc = json.loads(json.dumps(aw.status(Path(self.tmp.name) / "empty", {})))
        self.assertEqual(verdict(spec_of("autopilot.write_path"), 0, doc), ("pass", []))


class _Sender:
    """Stands in for ``graph_send.ActionSender``: the fake Graph answers 202."""

    def __init__(self, transport: Transport) -> None:
        self.transport = transport

    def dispatch(self, kind, sender, payload):
        self.transport({"kind": kind, "sender": sender, **payload}, "")
        return {"status": "sent", "http_status": 202, "missing": []}


if __name__ == "__main__":
    unittest.main()
