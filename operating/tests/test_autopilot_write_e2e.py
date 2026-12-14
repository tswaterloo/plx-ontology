"""The whole autopilot write path, end to end, against faithful fakes of each system
(``operating.tests.write_fakes``): readiness probe -> owner's go-live file -> gate and the
person's own opt-in -> routine rules -> adapter -> the real guarded write transport and
guard -> fake system -> audit row -> undo; kill switch, missing flag, unverified or
PHSI Group company, stale probe and missing scopes refuse.

Evidence label: isolated-fixture (no network; every token is a fixture string)."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import unittest

from integrations import live_source_guard as guard
from integrations import write_transports as wt
from integrations.plx_hub_guard import HubTransport
from operating import autopilot_write as aw
from operating import autopilot_write_adapters as wa
from operating import autopilot_write_readiness as rd
from operating.tests.test_autopilot_write import (BC_COMPANY, NOW, OWNER, Base, guard as people,
                                                  po_item)
from operating.tests.test_autopilot_write_systems import CASES, item
from operating.tests.write_fakes import FakeMC, FakeSystems

TENANT = "44444444-4444-4444-8444-444444444444"
PHSI = "55555555-5555-4555-8555-555555555555"
SANDBOX = "Sandbox2"
OPERATOR = "workbench.operator@isolated-fixture.example"
CASE = {name: prepared for name, prepared, _w, _u in CASES}


def token(*roles: str) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"roles": list(roles)}).encode()).decode()
    return "fixture." + body.rstrip("=") + ".fixture"


GRAPH_TOKEN = token("Calendars.ReadWrite", "Tasks.ReadWrite.All", "Sites.Selected")
BC_TOKEN = token("API.ReadWrite.All")


class Wired(Base):
    """The real guarded transports over the fakes (the tests are in the subclasses)."""

    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeSystems({BC_COMPANY: "PLX", PHSI: "PHSI Group"}, SANDBOX)
        self.mc_fake = FakeMC({"TASK-7"})
        self.graph_token, self.bc_token = GRAPH_TOKEN, BC_TOKEN
        self.env = {aw.MASTER_ENV: "1", "PLX_AUTOPILOT_BC_COMPANY_ID": BC_COMPANY,
                    "BC_TENANT_ID": TENANT, "PLX_BC_SANDBOX_ENVIRONMENT": SANDBOX,
                    "MC_MCP_API_KEY": "isolated-fixture-no-credential",
                    "MC_OPERATOR_EMAIL": OPERATOR,
                    "MC_WRITE_LEDGER": str(Path(self.tmp.name) / "mc-ledger.jsonl"),
                    "PORTAL_WRITE_URL": "https://portal.isolated-fixture.example",
                    "PORTAL_WRITE_KEY": "plx_isolated_fixture_portal_key",
                    "PLX_ACTIONS_GRAPH_CREDENTIALS": "AZURE",
                    "AZURE_TENANT_ID": TENANT,
                    "AZURE_CLIENT_ID": PHSI,
                    "AZURE_CLIENT_SECRET": "isolated-fixture-azure-secret",
                    "PLX_TEAMS_REDIRECT_URI": "https://wb.isolated-fixture.example/api/teams/callback"}

    # ------------------------------------------------------------ wiring
    def companies(self, url: str, bearer: str):
        self.assertIn(f"/{self.fake.environment}/api/v2.0/companies", url)
        return {"value": [{"id": BC_COMPANY, "name": "PLX"}, {"id": PHSI, "name": "PHSI Group"}]}

    def probe(self, env=None, **kw):
        # recorded at the real time: the executor trusts only a probe of the last 45 min
        found = rd.probe(self.state, env or self.env,
                         now=kw.pop("now", datetime.now(timezone.utc)),
                         graph_token=kw.pop("graph_token", lambda: self.graph_token),
                         bc_token=kw.pop("bc_token", lambda: self.bc_token),
                         bc_get=kw.pop("bc_get", self.companies))
        rd.record(self.state, found, env or self.env)
        return found

    def confirmed(self) -> aw.Approval:
        """A person's confirmed accept of the exact item, every kind opened to it: the only
        way an entry carrying a quantity, an amount or a date is written (owner: never an
        autopilot by itself)."""
        self.env = {**self.env, aw.APPROVED_ENV: ",".join(sorted(aw.KINDS))}
        return aw.Approval(by=(OWNER,), confirmed_live=True)

    def executor_e2e(self, env=None) -> aw.Executor:
        """The executor with the real guarded transports over the fakes, built from the
        environment the executor itself opened (go-live files, the recorded probe)."""
        env = env or self.env
        opened = aw.Executor(self.state, environ=env, adapters={}).environ
        on = guard.writes_enabled(opened)

        def graph(system):
            return wt.GraphWriteTransport(system, opened, bearer=lambda: self.graph_token,
                                          send=self.fake.send) if system in on else None
        bc = wt.BCWriteTransport(opened, bearer=lambda: self.bc_token, send=self.fake.send) \
            if "bc" in on else None
        hub = HubTransport(self.mc_fake.send, environ={}, clock=lambda: NOW,
                           sleep=lambda _s: None, jitter=lambda: 1.0)
        mc = wt.MCTaskTransport(opened, hub=hub, clock=lambda: NOW) \
            if opened.get(aw.MC_LIVE_ENV) == "1" else None
        adapters = {"bc_write": wa.BCAdapter(bc, environ=opened),
                    "planner_write": wa.PlannerAdapter(graph("planner"), environ=opened),
                    "calendar_write": wa.CalendarAdapter(graph("calendar"), environ=opened),
                    "sharepoint_write": wa.SharePointAdapter(graph("sharepoint"), environ=opened),
                    "mc_task": wa.MCTaskAdapter(mc, environ=opened)}
        return aw.Executor(self.state, environ=env, adapters=adapters, guard=people(),
                           commits=lambda text: [])

    def all_live(self) -> None:
        self.probe()
        self.go_live(("customer_order_intake",))


class EndToEnd(Wired):
    # ------------------------------------------------------------ the path
    def test_every_system_writes_audits_and_undoes_against_its_fake(self):
        self.all_live()
        yes = self.confirmed()
        when = iter(NOW + timedelta(hours=h) for h in range(40))   # under the hourly limit
        ex = self.executor_e2e()

        # BC (Sandbox2, company PLX): a new sales order, then its header edited, both undone
        created = ex.run(po_item(draft=False), next(when), yes)[0]
        self.assertEqual((created["status"], created["mode"]), ("done", "live"), created)
        doc_id = next(iter(self.fake.docs))
        self.assertEqual(self.fake.docs[doc_id]["customerNumber"], "C-1")
        self.assertIn(f"/{SANDBOX}/api/v2.0/companies({BC_COMPANY})/salesOrders",
                      self.fake.requests[0]["url"])
        etag = self.fake.docs[doc_id]["@odata.etag"]
        edit = item("bc-edit", write={
            "system": "bc", "operation": "sales_order_update",
            "target": {"document_id": doc_id},
            "payload": {"requestedDeliveryDate": "2026-11-20"},
            "precondition": {"etag": etag, "status": "Draft",
                             "prior": {"requestedDeliveryDate": "2026-11-18"}}})
        edited = ex.run(edit, next(when), yes)[0]
        self.assertEqual(edited["status"], "done", edited)
        self.assertEqual(self.fake.docs[doc_id]["requestedDeliveryDate"], "2026-11-20")
        self.assertEqual(ex.undo(edited["key"], next(when))["status"], "done")
        self.assertEqual(self.fake.docs[doc_id]["requestedDeliveryDate"], "2026-11-18")
        # the create's undo carries the etag BC answered; after the edit and its undo the
        # document moved on, so BC refuses it (412) and nothing is deleted
        stale = ex.undo(created["key"], next(when))
        self.assertEqual(stale["status"], "failed")
        self.assertIn(doc_id, self.fake.docs)
        # a second order, undone at once: BC deletes it with the etag it answered
        second = po_item(draft=False)
        second["item_id"] = "it_po_2"
        second["body"]["prepared"]["write"]["payload"]["externalDocumentNumber"] = "P-2"
        again = ex.run(second, next(when), yes)[0]
        self.assertEqual(again["status"], "done", again)
        self.assertEqual(len(self.fake.docs), 2)
        self.assertEqual(ex.undo(again["key"], next(when))["status"], "done")
        self.assertEqual(list(self.fake.docs), [doc_id])

        # Planner, calendar, SharePoint: create, then undo each
        for name, store in (("planner_create", "tasks"), ("calendar_create", "events"),
                            ("sp_item_create", "items")):
            with self.subTest(name):
                row = ex.run(item(name, **CASE[name]), next(when), yes)[0]
                self.assertEqual((row["status"], row["mode"]), ("done", "live"), row)
                self.assertEqual(len(getattr(self.fake, store)), 1)
                self.assertEqual(ex.undo(row["key"], next(when))["status"], "done")
                self.assertEqual(getattr(self.fake, store), {})

        # MC: a routine note through the MCP door, authorized by the person's own opt-in
        note = ex.run(item("mc", **CASE["mc_note"]), next(when), yes)[0]
        self.assertEqual(note["status"], "done", note)
        self.assertEqual(self.mc_fake.comments,
                         [{"taskId": "TASK-7", "notes": "Shipping docs filed in the job folder."}])
        self.assertIsNone(note["inverse"])

        # the audit: one attempt before each send, one outcome after, hash chain intact
        rows = ex.journal.rows()
        outcomes = [r for r in rows if r.get("event") == "outcome"]
        self.assertEqual(sum(r.get("event") == "attempt" for r in rows), len(outcomes))
        self.assertTrue(all(r.get("key") and r.get("workflow") and r.get("owner") == OWNER
                            for r in outcomes))
        audit = (self.state / aw.AUDIT_FILE).read_text()
        for secret in (GRAPH_TOKEN, BC_TOKEN, "isolated-fixture-no-credential"):
            self.assertNotIn(secret, audit)

    def test_kill_switch_file_beside_the_queue_stops_every_system(self):
        self.all_live()
        (aw.control_dir(self.state, {}) / "autopilot.off").write_text("")
        ex = self.executor_e2e()
        for name in ("planner_create", "calendar_create", "sp_item_create", "mc_note"):
            self.assertEqual(ex.run(item(name, **CASE[name]), NOW)[0]["status"], "killed")
        self.assertEqual(ex.run(po_item(draft=False), NOW)[0]["status"], "killed")
        self.assertEqual((self.fake.requests, self.mc_fake.requests), ([], []))

    def test_dry_run_per_system_until_its_flag_exists(self):
        self.probe()
        self.pass_gate()
        self.opt_in("customer_order_intake")
        self.flag("planner")                       # only Planner is opened
        ex = self.executor_e2e()
        self.assertEqual(ex.run(item("p", **CASE["planner_create"]), NOW)[0]["status"], "done")
        for name in ("calendar_create", "sp_item_create", "mc_note"):
            row = ex.run(item(name, **CASE[name]), NOW)[0]
            self.assertEqual(row["status"], "dry_run", name)
            self.assertTrue(row["reasons"][0].startswith("system_not_live:live-"), row)
        self.assertEqual(ex.run(po_item(draft=False), NOW)[0]["reasons"],
                         ["system_not_live:live-bc"])
        self.assertEqual(len(self.fake.requests), 1)
        self.assertEqual(self.mc_fake.requests, [])
        # the flag placed later counts at the next executor (no restart); an event commits
        # a date, so by itself it stays a dry run, now for that reason alone
        self.flag("calendar")
        row = self.executor_e2e().run(item("c2", **CASE["calendar_create"]), NOW)[0]
        self.assertEqual((row["status"], row["reasons"]), ("dry_run", ["commits:figure"]))

    def test_bc_opens_only_for_a_verified_allowed_sandbox_company(self):
        self.go_live(("customer_order_intake",))
        yes = self.confirmed()
        # no probe recorded: BC stays closed even with its go-live file
        ex = self.executor_e2e()
        self.assertNotIn("bc", guard.writes_enabled(ex.environ))
        self.assertEqual(ex.run(po_item(draft=False), NOW, yes)[0]["status"], "unavailable")
        # PHSI Group configured (Vince 11-18: every company): verified like any other
        phsi = {**self.env, "PLX_AUTOPILOT_BC_COMPANY_ID": PHSI}
        found = self.probe(phsi)["systems"]["bc"]
        self.assertNotEqual(found["status"], "blocked", found)
        self.assertEqual(found["company_name"], "PHSI Group")
        # Production as the target: live-bc alone does not open it (the second file is
        # the owner's; Production is written in BcProduction below)
        prod = {**self.env, "PLX_AUTOPILOT_BC_ENVIRONMENT": "Production"}
        self.fake.environment = "Production"
        got = self.probe(prod)["systems"]["bc"]
        self.assertEqual((got["status"], got["production_flag"]), ("ready-dry-run", False))
        opened = self.executor_e2e(prod).environ
        self.assertNotIn("bc", guard.writes_enabled(opened))
        self.assertNotIn("PLX_WRITES_SANDBOX_LIVE", opened)
        self.assertNotIn(aw.BC_PRODUCTION_ENV, opened)
        self.fake.environment = SANDBOX
        # a probe that verified PLX does not open BC for another company id or tenant
        # configured after it (review f90e2811ba): nothing is sent to PHSI Group
        self.probe()
        for changed in ({"PLX_AUTOPILOT_BC_COMPANY_ID": PHSI},
                        {"BC_TENANT_ID": "77777777-7777-4777-8777-777777777777"}):
            env = {**self.env, **changed}
            ex = self.executor_e2e(env)
            self.assertNotIn("bc", guard.writes_enabled(ex.environ))
            self.assertEqual(ex.run(po_item(draft=False), NOW, yes)[0]["status"], "unavailable")
        # the host's own BC switch (the desk's) does not open it here either
        host = {**self.env, "PLX_AUTOPILOT_BC_COMPANY_ID": PHSI,
                guard.WRITES_FLAG: "bc,planner", "PLX_WRITES_SANDBOX_LIVE": "1",
                "PLX_WRITES_SCOPES_GRANTED": "bc"}
        opened = guard.writes_enabled(self.executor_e2e(host).environ)
        self.assertNotIn("bc", opened)
        self.assertIn("planner", opened)
        # a verified probe older than three runs no longer counts
        self.probe()
        self.assertTrue(rd.bc_verified(self.state, self.env))
        self.probe(now=datetime.now(timezone.utc) - rd.MAX_AGE - timedelta(minutes=1))
        self.assertFalse(rd.bc_verified(self.state, self.env))
        self.assertEqual(self.fake.requests, [])

    def test_probe_reports_each_status_with_the_exact_missing_permission(self):
        # nothing configured: blocked everywhere, and never a token in the record
        bare = rd.probe(self.state, {aw.CONTROL_ENV: str(aw.control_dir(self.state, {})),
                                     "PLX_ACTIONS_GRAPH_CREDENTIALS": "NOPE"}, now=NOW,
                        graph_token=lambda: self.graph_token)
        self.assertEqual({s: v["status"] for s, v in bare["systems"].items()},
                         {s: "blocked" for s in rd.SYSTEMS})
        # tokens without the write roles: scope missing, naming the permission
        self.graph_token, self.bc_token = token("Mail.Send"), token("app_access")
        got = self.probe()["systems"]
        self.assertEqual(got["planner"]["status"], "ready-but-scope-missing")
        self.assertIn("Tasks.ReadWrite.All", got["planner"]["missing"][0])
        self.assertIn("Calendars.ReadWrite", got["calendar"]["missing"][0])
        self.assertIn("Sites.Selected", got["sharepoint"]["missing"][0])
        self.assertEqual(got["bc"]["status"], "ready-but-scope-missing")
        self.assertIn("API.ReadWrite.All", got["bc"]["missing"][0])
        # the BC app not registered in BC: its company read answers 403
        self.graph_token, self.bc_token = GRAPH_TOKEN, BC_TOKEN

        class Refused(Exception):
            status = 403

        def refused(url, bearer):
            raise Refused()
        got = self.probe(bc_get=refused)["systems"]["bc"]
        self.assertIn("not registered in BC", got["missing"][-1])
        # every scope present: dry run until the owner's file, then live
        got = self.probe()["systems"]
        self.assertEqual({s: v["status"] for s, v in got.items()},
                         {s: "ready-dry-run" for s in rd.SYSTEMS})
        self.flag("bc", "calendar")
        got = self.probe()["systems"]
        self.assertEqual((got["bc"]["status"], got["calendar"]["status"],
                          got["planner"]["status"]), ("ready-live", "ready-live", "ready-dry-run"))
        text = (aw.control_dir(self.state, {}) / rd.READINESS_FILE).read_text()
        for secret in (GRAPH_TOKEN, BC_TOKEN, "isolated-fixture-no-credential",
                       "plx_isolated_fixture_portal_key", "isolated-fixture-azure-secret"):
            self.assertNotIn(secret, text)
        # portal & teams stay strictly confirm-gated: live-* file alone stays ready-dry-run
        # until the explicit env switches are also present
        self.assertIn("portal", rd.SYSTEMS)
        self.assertIn("teams", rd.SYSTEMS)
        self.flag("portal", "teams")
        gated = self.probe()["systems"]
        self.assertEqual(gated["portal"]["status"], "ready-dry-run")
        self.assertTrue(gated["portal"]["confirm_gated"])
        only_transport = self.probe({**self.env, guard.WRITES_FLAG: "portal"})
        self.assertEqual(only_transport["systems"]["portal"]["status"], "ready-dry-run")
        self.assertEqual(gated["teams"]["status"], "ready-dry-run")
        self.assertTrue(gated["teams"]["delegated_only"])
        self.assertEqual(gated["teams"]["connected_users"], 0)
        # explicit env flags open them only when configured + live-* flag present
        explicit = self.probe({
            **self.env,
            guard.WRITES_FLAG: "portal,teams",
            aw.APPROVED_ENV: "portal_write",
            guard.ACTION_FLAG: "1",
        })["systems"]
        self.assertEqual(explicit["portal"]["status"], "ready-live")
        self.assertEqual(explicit["teams"]["status"], "ready-live")
        # bad portal key prefix stays blocked even with live-portal + env switch
        bad_portal = self.probe({
            **self.env,
            "PORTAL_WRITE_KEY": "not_a_plx_key",
            guard.WRITES_FLAG: "portal",
        })["systems"]["portal"]
        self.assertEqual(bad_portal["status"], "blocked")
        # owner rw + group read (the API runs as another user of the control dir's
        # group and must read it to open BC), never world-readable
        self.assertEqual(oct((aw.control_dir(self.state, {}) / rd.READINESS_FILE)
                             .stat().st_mode & 0o777), "0o640")

    def test_not_routine_and_malformed_bc_actions_never_reach_the_system(self):
        self.all_live()
        ex = self.executor_e2e()
        doc = "66666666-6666-4666-8666-666666666666"
        # a delete of an open order: Ricardo's scope allows it, but it has no undo: never
        # automatic
        delete = item("del", write={"system": "bc", "operation": "sales_order_delete",
                                    "target": {"document_id": doc},
                                    "precondition": {"etag": "W/\"1\"", "status": "Open",
                                                     "shipped": 0}})
        self.assertEqual(ex.run(delete, NOW)[0]["reasons"],
                         ["operation_not_routine:sales_order_delete"])
        # a price on a new order's line
        self.assertEqual(ex.run(po_item(price=True, draft=False), NOW)[0]["status"],
                         "not_routine")
        # a header edit without the prior values, or of a field outside the closed set
        for payload, pre in (({"requestedDeliveryDate": "2026-11-20"},
                              {"etag": "W/\"1\"", "status": "Open"}),
                             ({"customerNumber": "C-2"},
                              {"etag": "W/\"1\"", "status": "Open",
                               "prior": {"customerNumber": "C-1"}})):
            row = ex.run(item(f"e{len(payload)}{len(pre)}", write={
                "system": "bc", "operation": "sales_order_update",
                "target": {"document_id": doc}, "payload": payload, "precondition": pre}),
                NOW)[0]
            self.assertIn(row["status"], ("not_routine", "refused"), row)
        self.assertEqual(self.fake.requests, [])

    def test_bc_delete_shape_needs_an_open_unshipped_order(self):
        bc = wa.BCAdapter(environ={"PLX_AUTOPILOT_BC_COMPANY_ID": BC_COMPANY,
                                   "PLX_BC_SANDBOX_ENVIRONMENT": SANDBOX})
        doc = "66666666-6666-4666-8666-666666666666"

        def action(**pre):
            return {"operation": "purchase_order_delete", "target": {"document_id": doc},
                    "precondition": {"etag": "W/\"1\"", **pre}}
        req = bc.request(action(status="Open", received=0))
        self.assertEqual((req["method"], req["headers"]), ("DELETE", {"If-Match": "W/\"1\""}))
        self.assertTrue(req["url"].endswith(f"/{SANDBOX}/api/v2.0/companies({BC_COMPANY})/"
                                            f"purchaseOrders({doc})"))
        self.assertIsNone(bc.undo_request(action(status="Open", received=0), req))
        for pre in ({"status": "Released", "received": 0}, {"status": "Open", "received": 2},
                    {"status": "Open"}, {"status": "Open", "received": True}):
            with self.assertRaises(wa.AdapterRefused):
                bc.request(action(**pre))
        self.assertEqual(guard.write_shape("DELETE", "https://api.businesscentral.dynamics.com"
                                           + req["url"].replace("{tenant}", TENANT)), "bc")

    def test_mc_note_needs_a_checkout_and_never_sends_other_tools(self):
        self.all_live()
        ex = self.executor_e2e()
        other = {"write": {**CASE["mc_note"]["write"], "target": {"task_id": "TASK-8"}}}
        row = ex.run(item("mc8", **other), NOW)[0]
        self.assertIn(row["status"], ("failed", "unknown"), row)
        self.assertEqual(self.mc_fake.comments, [])
        # mc_update_task is never sent, whatever is opened
        transport = ex.adapters["mc_task"].transport
        status, body = transport({"body": {"params": {"name": "mc_update_task",
                                                      "arguments": {"taskId": "TASK-7"}}},
                                  "acting_for": OWNER}, "k")
        self.assertEqual((status, body["code"]), (400, "tool_never_sent"))
        # no authorizing person: refused before any call
        status, body = transport(wa.MCTaskAdapter().request(
            {"operation": "task_note", "target": {"task_id": "TASK-7"},
             "payload": {"notes": "x"}}), "k2")
        self.assertEqual((status, body["code"]), (400, "no_authorizing_person"))
        self.assertEqual([r["arguments"]["taskId"] for r in self.mc_fake.requests], ["TASK-8"])


DOC_ID = "77777777-7777-4777-8777-777777777777"
CHARGE = {"lineType": "Account", "lineObjectNumber": "40100", "description": "Freight",
          "quantity": 1, "unitPrice": "185.00"}
PROPOSED = {"sales_order_charge_line": CHARGE, "sales_invoice_charge_line": CHARGE,
            "purchase_order_attach": {"attachment": "Attachment:pod-1", "fileName": "POD 1.pdf"},
            "sales_order_attach": {"attachment": "Attachment:coa-2", "fileName": "COA.pdf"},
            "sales_invoice_attach": {"attachment": "Attachment:inv-3", "fileName": "Inv.pdf"}}


def proposed_item(n: int, operation: str, payload: dict) -> dict:
    found = item(900 + n, write={"system": "bc", "operation": operation,
                                 "target": {"company_id": BC_COMPANY, "document_id": DOC_ID},
                                 "payload": payload})
    found["autopilot"] = "customer_po"
    return found


class ProposalOnly(Wired):
    """A charge line and a file attached to a BC document are proposed for a person to do
    and never performed (``Adapter.PROPOSAL_ONLY``): with BC live, the gate passed and the
    owner's confirmed approval, the same path that writes a new order writes none of them."""

    def setUp(self) -> None:
        super().setUp()
        self.env[aw.APPROVED_ENV] = "bc_write"

    def test_live_approved_and_confirmed_still_performs_nothing(self):
        from operating import autopilot_jobs as aj
        self.all_live()
        ex = self.executor_e2e()
        mine = aw.Approval(by=(OWNER,), confirmed_live=True)
        control = ex.run(po_item(draft=False), NOW, mine)[0]
        self.assertEqual((control["status"], control["mode"]), ("done", "live"), control)
        sent = len(self.fake.requests)
        rules = json.loads(Path(aw.__file__).with_name("autopilot_write_rules.json").read_text())
        rules["actions"]["bc_write"]["operations"].update({op: {} for op in PROPOSED})
        listed = Path(self.tmp.name) / "rules-listed.json"
        listed.write_text(json.dumps(rules))
        for n, (operation, payload) in enumerate(PROPOSED.items()):
            with self.subTest(operation):
                # the gate alone: never routine (an operation the rules do not list)
                gated = ex.run(proposed_item(n, operation, payload), NOW)[0]
                self.assertEqual(gated["status"], "not_routine", gated)
                # rules that listed it as routine, the owner's confirmed approval: a dry
                # run saying why, nothing performed
                ex.rules_path = listed
                row = ex.run(proposed_item(n, operation, payload),
                             NOW + timedelta(minutes=n), mine)[0]
                ex.rules_path = None
                if "unitPrice" in payload:     # a price field: never routine either
                    self.assertEqual((row["status"], row["reasons"]),
                                     ("not_routine", ["field:unitPrice"]), row)
                else:
                    self.assertEqual((row["status"], row["mode"], row["reasons"][0]),
                                     ("dry_run", "dry_run", f"proposal_only:{operation}"), row)
                    self.assertEqual(row["request"]["proposal_only"],
                                     wa.BCAdapter.PROPOSAL_ONLY[operation])
                # a job may propose it, its shape checked like any write
                self.assertEqual(aj.check("plx.prepare_write", {
                    "system": "bc", "operation": operation,
                    "target": {"company_name": "PLX", "document_id": DOC_ID},
                    "change": payload, "reason": "The POD came in for this order."}), [])
        self.assertEqual(len(self.fake.requests), sent)
        self.assertFalse(any(r.get("event") == "attempt" and "proposal_only" in
                             json.dumps(r.get("request")) for r in ex.journal.rows()))
        # the adapter itself refuses one, whatever called it
        bc = ex.adapters["bc_write"]
        req = bc.request({"operation": "sales_order_charge_line",
                          "target": {"company_id": BC_COMPANY, "document_id": DOC_ID},
                          "payload": CHARGE})
        self.assertEqual(bc.perform(req, "k1")["status"], "not_performed")
        self.assertEqual(len(self.fake.requests), sent)

    def test_a_malformed_proposal_is_refused(self):
        from operating import autopilot_jobs as aj
        bad = [("sales_order_charge_line", {**CHARGE, "lineType": "Item"}),
               ("sales_order_charge_line", {**CHARGE, "unitPrice": "0"}),
               ("sales_order_charge_line", {**CHARGE, "unitPrice": "-5"}),
               ("sales_invoice_charge_line", {**CHARGE, "discountPercent": 10}),
               ("sales_order_charge_line", {k: v for k, v in CHARGE.items()
                                            if k != "lineObjectNumber"}),
               ("purchase_order_attach", {"attachment": "Email:m1", "fileName": "a.pdf"}),
               ("purchase_order_attach", {"attachment": "Attachment:a", "fileName": "../a.pdf"}),
               ("purchase_order_attach", {"attachment": "Attachment:a", "fileName": "a.pdf",
                                          "content_b64": "AAAA"})]
        for operation, payload in bad:
            with self.subTest(operation=operation, payload=payload):
                self.assertTrue(aj.check("plx.prepare_write", {
                    "system": "bc", "operation": operation,
                    "target": {"company_name": "PLX", "document_id": DOC_ID},
                    "change": payload, "reason": "x"}))
        lines = [l for l in aj.catalogue() if "_charge_line" in l or "_attach" in l]
        self.assertEqual(len(lines), len(PROPOSED))
        self.assertTrue(all("never performed" in l for l in lines))


class BcProduction(Wired):
    """AUDIT2-07/V-21 (owner 11-11: BC writes go to the real company, no sandbox): the
    executor writes BC Production behind ``live-bc`` and ``live-bc-production``, a probe
    of Production that verified an allowed company, and only on a named person's
    confirmed approval of the exact item; the unattended gate never writes it."""

    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeSystems({BC_COMPANY: "PLX", PHSI: "PHSI Group"}, "Production")
        self.env = {k: v for k, v in self.env.items() if k != "PLX_BC_SANDBOX_ENVIRONMENT"}
        self.env[aw.APPROVED_ENV] = "bc_write"

    def production_file(self) -> None:
        (aw.control_dir(self.state, {}) / aw.BC_PRODUCTION_FLAG).write_text("")

    def approve(self, ex, row, now, **kw):
        return ex.run(row, now, aw.Approval(by=(OWNER,), **kw))[0]

    def test_only_both_files_a_verified_probe_and_a_confirmed_approval_write_it(self):
        self.all_live()                       # gate passed, opted in, live-bc placed
        self.assertEqual(rd.bc_environment(self.env), "Production")
        # live-bc alone: Production stays closed, the approval cannot reach BC
        ex = self.executor_e2e()
        self.assertNotIn("bc", guard.writes_enabled(ex.environ))
        self.assertEqual(self.approve(ex, po_item(draft=False), NOW,
                                      confirmed_live=True)["status"], "unavailable")
        self.production_file()
        got = self.probe()["systems"]["bc"]
        self.assertEqual((got["status"], got["production_flag"]), ("ready-live", True))
        ex = self.executor_e2e()
        self.assertEqual(ex.environ.get("PLX_WRITES_LIVE"), "1")
        self.assertNotIn("PLX_WRITES_SANDBOX_LIVE", ex.environ)
        # the unattended gate: a dry run naming why, nothing sent
        gated = ex.run(po_item(draft=False), NOW)[0]
        self.assertEqual((gated["status"], gated["reasons"]),
                         ("dry_run", ["bc_production_needs_approval"]), gated)
        # an approval not yet confirmed live: nothing sent either
        unconfirmed = self.approve(ex, po_item(draft=False), NOW)
        self.assertEqual(unconfirmed["status"], "needs_confirm", unconfirmed)
        self.assertEqual(self.fake.requests, [])
        # the item's owner approved and confirmed: written to Production, then undone
        done = self.approve(ex, po_item(draft=False), NOW, confirmed_live=True)
        self.assertEqual((done["status"], done["mode"], done["live_by"]),
                         ("done", "live", "approval"), done)
        self.assertIn(f"/Production/api/v2.0/companies({BC_COMPANY})/salesOrders",
                      self.fake.requests[0]["url"])
        self.assertEqual(len(self.fake.docs), 1)
        self.assertEqual(ex.undo(done["key"], NOW + timedelta(minutes=5))["status"], "done")
        self.assertEqual(self.fake.docs, {})

    def test_a_confirmed_accept_of_a_gate_live_item_writes_it_the_unattended_run_does_not(self):
        # the Autopilot page's path: no per-kind switch, the item is live by its gate and
        # the owner accepts it; the confirmed accept is the approval for Production
        self.env.pop(aw.APPROVED_ENV)
        self.all_live()
        self.production_file()
        self.probe()
        ex = self.executor_e2e()
        self.assertIn("bc", guard.writes_enabled(ex.environ))
        gated = ex.run(po_item(draft=False), NOW)[0]
        self.assertEqual((gated["status"], gated["reasons"]),
                         ("dry_run", ["bc_production_needs_approval"]), gated)
        unconfirmed = self.approve(ex, po_item(draft=False), NOW)
        self.assertEqual((unconfirmed["status"], unconfirmed["reasons"]),
                         ("needs_confirm", ["live_needs_confirm:gate"]), unconfirmed)
        self.assertEqual(self.fake.requests, [])
        done = self.approve(ex, po_item(draft=False), NOW, confirmed_live=True)
        self.assertEqual((done["status"], done["mode"], done["live_by"]),
                         ("done", "live", "gate"), done)
        self.assertIn(f"/Production/api/v2.0/companies({BC_COMPANY})/salesOrders",
                      self.fake.requests[0]["url"])
        # the same item is not written twice, and the unattended run stays a dry run
        again = self.approve(ex, po_item(draft=False), NOW, confirmed_live=True)
        self.assertEqual(again["status"], "duplicate", again)
        self.assertEqual(ex.run(po_item(draft=False), NOW)[0]["reasons"],
                         ["bc_production_needs_approval"])
        self.assertEqual(len(self.fake.requests), 1)

    def test_production_stays_closed_for_phsi_a_stale_probe_or_a_removed_file(self):
        self.all_live()
        self.production_file()
        # a company id configured after the probe verified another: Production stays
        # closed for it (PHSI Group itself is written since 11-18 once verified)
        self.probe()
        phsi = {**self.env, "PLX_AUTOPILOT_BC_COMPANY_ID": PHSI}
        ex = self.executor_e2e(phsi)
        self.assertNotIn("bc", guard.writes_enabled(ex.environ))
        self.assertEqual(self.approve(ex, po_item(draft=False), NOW,
                                      confirmed_live=True)["status"], "unavailable")
        # the host's own desk switches do not open Production without the owner's files
        self.probe()
        (aw.control_dir(self.state, {}) / aw.BC_PRODUCTION_FLAG).unlink()
        host = {**self.env, guard.WRITES_FLAG: "bc", "PLX_WRITES_LIVE": "1",
                "PLX_WRITES_SCOPES_GRANTED": "bc", aw.BC_PRODUCTION_ENV: "1"}
        opened = self.executor_e2e(host).environ
        self.assertNotIn("bc", guard.writes_enabled(opened))
        self.assertNotIn(aw.BC_PRODUCTION_ENV, opened)
        # a symlink is not the owner's file
        target = Path(self.tmp.name) / "elsewhere"
        target.write_text("")
        (aw.control_dir(self.state, {}) / aw.BC_PRODUCTION_FLAG).symlink_to(target)
        self.assertFalse(aw.bc_production_on(self.state, self.env))
        self.assertNotIn("bc", guard.writes_enabled(self.executor_e2e().environ))
        # the real file but a probe older than 45 min: closed
        (aw.control_dir(self.state, {}) / aw.BC_PRODUCTION_FLAG).unlink()
        self.production_file()
        self.probe(now=datetime.now(timezone.utc) - rd.MAX_AGE - timedelta(minutes=1))
        self.assertNotIn("bc", guard.writes_enabled(self.executor_e2e().environ))
        self.assertEqual(self.fake.requests, [])

    def test_a_request_to_an_unexpected_environment_is_held_to_the_production_rule(self):
        sandboxed = {"PLX_BC_SANDBOX_ENVIRONMENT": SANDBOX}
        for url, expect in ((f"/v2.0/{{tenant}}/{SANDBOX}/api/v2.0/x", False),
                            ("/v2.0/{tenant}/Production/api/v2.0/x", True),
                            ("/v2.0/{tenant}/Other/api/v2.0/x", True), ("", True)):
            with self.subTest(url):
                self.assertIs(aw._bc_production("bc_write", {"url": url}, sandboxed), expect)
        self.assertIs(aw._bc_production("bc_write", {"url": "/v2.0/{tenant}/Production/x"},
                                        {"PLX_BC_SANDBOX_ENVIRONMENT": "Production"}), True)
        self.assertIs(aw._bc_production("planner_write", {"url": ""}, {}), False)


class BcCompanies(Wired):
    """The companies as BC names them (My Company = PLX Manufacturing, PLX Distribution =
    Petra Soap Distribution, PLX Consol = PHSI Group) and more than one company."""

    MYCO = "66666666-6666-4666-8666-666666666666"
    DIST = "88888888-8888-4888-8888-888888888888"

    def setUp(self) -> None:
        super().setUp()
        self.names = {self.MYCO: "My Company", self.DIST: "PLX Distribution",
                      PHSI: "PLX Consol"}
        self.fake = FakeSystems(self.names, SANDBOX)
        self.env = {**self.env, rd.COMPANY_ENV: self.MYCO,
                    rd.EXTRA_COMPANIES_ENV: self.DIST.upper()}

    def companies(self, url: str, bearer: str):
        return {"value": [{"id": k, "name": v} for k, v in self.names.items()]}

    def test_plx_and_petra_soap_open_phsi_never_and_each_action_names_its_company(self):
        self.go_live(("customer_order_intake",))
        yes = self.confirmed()
        found = self.probe()["systems"]["bc"]
        self.assertEqual(found["status"], "ready-live", found)
        self.assertEqual(found["company_ids"], [self.MYCO, self.DIST])
        # the API's user reads the record through the control directory's group
        record = aw.control_dir(self.state, self.env) / rd.READINESS_FILE
        self.assertEqual(record.stat().st_mode & 0o777, 0o640)
        when = iter(NOW + timedelta(hours=h) for h in range(10))
        ex = self.executor_e2e()
        default = ex.run(po_item(draft=False), next(when), yes)[0]
        self.assertEqual(default["status"], "done", default)
        self.assertIn(f"/companies({self.MYCO})/salesOrders", self.fake.requests[-1]["url"])
        named = po_item(draft=False)
        named["item_id"] = "it_po_dist"
        named["body"]["prepared"]["write"]["target"] = {"company_id": self.DIST.upper()}
        done = ex.run(named, next(when), yes)[0]
        self.assertEqual(done["status"], "done", done)
        self.assertIn(f"/companies({self.DIST})/salesOrders", self.fake.requests[-1]["url"])
        sent = len(self.fake.requests)
        # a company outside the configured ones (PHSI Group, or a value that is no id)
        # is refused before anything is sent
        for other in (PHSI, "PLX Consol", 7):
            bad = po_item(draft=False)
            bad["item_id"] = f"it_po_{other}"
            bad["body"]["prepared"]["write"]["target"] = {"company_id": other}
            got = ex.run(bad, next(when), yes)[0]
            self.assertEqual(got["status"], "refused", got)
        self.assertEqual(len(self.fake.requests), sent)
        # a probe verifies the configured list as a whole: one id dropped or added after
        # it, BC is closed until the next probe
        self.assertFalse(rd.bc_verified(self.state, {**self.env, rd.EXTRA_COMPANIES_ENV: ""}))

    def test_an_approved_kind_the_system_cannot_write_is_never_offered_a_confirm(self):
        # BC opened to approved writes by the owner, but no probe verified the companies:
        # the accept's preview says unavailable (why), not "confirm to perform live"
        self.flag("bc", "bc-production")
        env = {**self.env, aw.APPROVED_ENV: "bc_write"}
        ex = self.executor_e2e(env)
        got = ex.run(po_item(draft=False), NOW,
                     aw.Approval(by=(OWNER,), origin="instruction"))[0]
        self.assertEqual((got["status"], got["mode"]), ("unavailable", "live"), got)
        self.assertTrue(got["reasons"])
        self.probe(env)
        got = self.executor_e2e(env).run(po_item(draft=False), NOW,
                                         aw.Approval(by=(OWNER,), origin="instruction"))[0]
        self.assertEqual(got["status"], "needs_confirm", got)
        self.assertEqual(self.fake.requests, [])

    def test_a_malformed_list_keeps_bc_closed_and_plx_consol_opens(self):
        self.go_live(("customer_order_intake",))
        # Vince 11-18: every company, PLX Consol (PHSI Group) included, once verified
        for changed in ({rd.EXTRA_COMPANIES_ENV: f"{self.DIST},{PHSI}"},
                        {rd.COMPANY_ENV: PHSI, rd.EXTRA_COMPANIES_ENV: ""}):
            found = self.probe({**self.env, **changed})["systems"]["bc"]
            self.assertEqual(found["status"], "ready-live", (changed, found))
        self.assertTrue(rd.company_allowed("PLX Consol"))
        self.assertFalse(rd.company_allowed(""))
        self.fake.requests.clear()
        cases = ({rd.EXTRA_COMPANIES_ENV: f"{self.DIST},not-a-guid"},
                 {rd.COMPANY_ENV: "", rd.EXTRA_COMPANIES_ENV: self.DIST})
        for changed in cases:
            env = {**self.env, **changed}
            found = self.probe(env)["systems"]["bc"]
            self.assertEqual(found["status"], "blocked", (changed, found))
            self.assertNotIn("bc", guard.writes_enabled(self.executor_e2e(env).environ))
        self.assertEqual(self.fake.requests, [])


class EnvFiles(unittest.TestCase):
    def test_env_files_add_credentials_only_never_switches(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "vince-graph.env"
            good.write_text("AZURE_CLIENT_ID=abc\nexport BC_TENANT_ID='t'\n"
                            "PLX_WRITES_LIVE_SYSTEMS=bc\nPLX_AUTOPILOT_WRITES=1\n"
                            "PLX_WRITES_SANDBOX_LIVE=1\nMC_MCP_API_KEY=k\n")
            os.chmod(good, 0o600)
            loose = Path(tmp) / "vince-loose.env"
            loose.write_text("AZURE_CLIENT_SECRET=s\n")
            os.chmod(loose, 0o666)
            env = rd.write_environ({rd.ENV_FILES_ENV: str(Path(tmp) / "vince-*.env"),
                                    "MC_MCP_API_KEY": "process"})
            self.assertEqual((env["AZURE_CLIENT_ID"], env["BC_TENANT_ID"], env["MC_MCP_API_KEY"]),
                             ("abc", "t", "process"))
            for switch in ("PLX_WRITES_LIVE_SYSTEMS", "PLX_AUTOPILOT_WRITES",
                           "PLX_WRITES_SANDBOX_LIVE", "AZURE_CLIENT_SECRET"):
                self.assertNotIn(switch, env)
            # an injected environment without the setting reads no host file
            ex = aw.Executor(Path(tmp) / "state", environ={}, adapters={})
            self.assertNotIn("AZURE_CLIENT_ID", ex.environ)


if __name__ == "__main__":
    unittest.main()
