"""Service sessions on a Microsoft-mode API (``operator_api.service_login``), through the real
ticket path: ``POST /api/auth/service-login`` takes only a ticket the host minted for a
service; a person's ticket is refused (and not used up), so people sign in with Microsoft
only. The operator walk (``ops_walk``) uses the app as the owner does but is refused, on the
server, every route that reaches the outside world and every write route nobody classified;
the kill switch turns a service off at sign-in and on every request; the ticket's lifetime
bounds the session; every sign-in and request is logged with the service."""

from __future__ import annotations

import json
import os
import re
import time
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from operating import session_identity as si
from operating.tests.test_session_identity import OID_A, SECRET, TID, Fixture
from operator_api import service_login as sl
from operator_api.app import PUBLIC_ROUTES, create_app
from operator_api.auth import DevAuth, EntraAuth, ticket_identity
from operator_api.mock import MockBackend
from operator_api.tests.test_canary_session import PROXIED

READS = {"GET", "HEAD", "OPTIONS"}


def write_routes(app):
    """Every (method, route template) the app serves that is not a read."""
    return {(method, route.path) for route in app.routes
            for method in (getattr(route, "methods", None) or ()) if method not in READS}


def concrete(template):
    """A request path for a route template (a matter id where the route takes one, else a
    plain value)."""
    return re.sub(r"\{[^}]+\}", lambda p: "a" * 24 if p.group(0).endswith(":matter}")
                  else "1", template)


def _sample(schema, defs):
    """A value of a JSON schema: required fields only, first enum member."""
    if "$ref" in schema:
        return _sample(defs[schema["$ref"].split("/")[-1]], defs)
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            options = [o for o in schema[key] if o.get("type") != "null"]
            return _sample(options[0], defs) if options else None
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    kind = schema.get("type")
    if kind == "object":
        props = schema.get("properties", {})
        return {k: _sample(props[k], defs) for k in schema.get("required", []) if k in props}
    return {"string": "x1", "integer": 1, "number": 1, "boolean": True, "array": []}.get(kind)


def _enums(schema, defs):
    if "$ref" in schema:
        return _enums(defs[schema["$ref"].split("/")[-1]], defs)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            return [v for o in schema[key] for v in _enums(o, defs)]
    return list(schema.get("enum", ()))


def bodies(route):
    """Request bodies for a route: one minimal body, then one per value of each enum field
    (so a decision route is called with accept as well as reject)."""
    field = getattr(route, "body_field", None)
    model = getattr(field, "type_", None)
    if model is None or not hasattr(model, "model_json_schema"):
        return [{}]
    schema = model.model_json_schema()
    defs = schema.get("$defs", {})
    base = _sample(schema, defs) or {}
    out = [base]
    for name, prop in schema.get("properties", {}).items():
        for value in _enums(prop, defs):
            out.append({**base, name: value})
    return out


# the code that reaches the outside world, patched to record (never to run) in the
# route walk below: a card send, a prepared change's confirm/undo/retry, a BC write's
# approval and execution, an autopilot's write path run and undo, the Teams sign-in
DEEP_SINKS = (("operating.card_actions", "ActionDesk", "confirm"),
              ("integrations.graph_send", "ActionSender", "dispatch"),
              ("operating.prepared_writes", "Desk", "confirm"),
              ("operating.prepared_writes", "Desk", "undo"),
              ("operating.prepared_writes", "Desk", "retry"),
              ("operating.write_intents", "WriteDesk", "approve"),
              ("operating.write_intents", "WriteDesk", "execute"),
              ("operating.autopilot_write", "Executor", "run"),
              ("operating.autopilot_write", "Executor", "undo"))
# the backend methods that act outside or arm later automatic action, each refused to the
# walk at its source (``service_login.outside_world``)
SINK_METHODS = {"ActionsMixin.action_confirm", "PreparedWritesMixin.prepared_confirm",
                "PreparedWritesMixin.prepared_undo", "PreparedWritesMixin.prepared_retry",
                "WriteIntentsMixin.write_approve", "WriteIntentsMixin.write_execute",
                "AutopilotAreaMixin.autopilot_global", "AutopilotAreaMixin.autopilot_opt_in",
                "AutopilotAreaMixin.autopilot_mode", "AutopilotAreaMixin.autopilot_pause",
                "AutopilotAreaMixin.autopilot_undo", "AutopilotStudioMixin.autopilot_set_mode",
                "AssistSwitchMixin.autopilot_always", "InstructMixin.upload_approve",
                "SharePointSaveMixin.sharepoint_upload_artifact", "TeamsConnectMixin.teams_connect",
                "TeamsConnectMixin.teams_disconnect"}


class ServiceLoginFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.switch_path = self.dir / "service-sessions.conf"
        self.set_switch("ops_walk=on\nops_canary=on\n")
        self.guard = si.TicketReplayGuard(self.dir / "once.db")

    def walk_reader(self):
        from operator_api.auth import Reader
        session = si.employee_session(self.resolver(), channel=si.CHANNEL_CONSOLE,
                                      ticket=self.walk_ticket(), secret=SECRET)
        return Reader(session, "entra", "Walk")

    def set_switch(self, text, mode=0o644):
        self.switch_path.write_text(text)
        os.chmod(self.switch_path, mode)

    def walk_ticket(self, **kw):
        return self.ticket(jti=si.service_jti(si.SERVICE_WALK), **kw)

    def entra_app(self):
        resolver = self.resolver()
        auth = EntraAuth(SimpleNamespace(tenant_id=resolver.policy.entra_tenant_id),
                         resolver, self.guard)
        sl.serve_entra(auth, resolver, SECRET, self.guard, self.dir / "service-sessions.json",
                       switch=sl.Switch(str(self.switch_path), owner_uid=os.getuid()))
        backend = MockBackend()
        backend.state_dir = self.dir / "api-state"
        backend.state_dir.mkdir(exist_ok=True)
        return create_app(backend, auth, secure_cookie=False)

    def dev_app(self):
        dev = DevAuth(ticket_identity=ticket_identity(self.resolver(), SECRET, self.guard),
                      sign_in_identity=ticket_identity(self.resolver(), SECRET, self.guard,
                                                       single_use=True), mode="dev")
        dev.service_login = sl.ServiceLogin(dev, SECRET, entra=False,
                                            switch=sl.Switch(str(self.switch_path),
                                                             owner_uid=os.getuid()))
        backend = MockBackend()
        backend.state_dir = self.dir / "api-state-dev"
        backend.state_dir.mkdir(exist_ok=True)
        return create_app(backend, dev, secure_cookie=False)

    def sign_in(self, client, ticket, status=200):
        got = client.post("/api/auth/service-login", json={"ticket": ticket}, headers=PROXIED)
        self.assertEqual(got.status_code, status, got.text)
        return got

    @staticmethod
    def code(response):
        return response.json()["error"]["code"]


class PeopleStayOnMicrosoft(ServiceLoginFixture):
    def test_a_persons_ticket_is_refused_and_not_used_up(self):
        client = TestClient(self.entra_app(), base_url="http://testserver")
        person = self.ticket()
        with self.assertLogs("operator_api.auth", "INFO") as logs:
            refused = self.sign_in(client, person, 403)
        self.assertEqual(self.code(refused), "service_ticket_required")
        self.assertIn('"event": "service_login"', "\n".join(logs.output))
        self.assertNotIn(person, "\n".join(logs.output))
        # not used up: the person's link still works where a person's link is served
        import hashlib
        claims = si.verify_session_ticket(person, SECRET)
        self.assertFalse(self.guard.used_ref(
            hashlib.sha256(claims["jti"].encode()).hexdigest()))
        # nor is a person's ticket a session through the cookie path, nor dev-login served
        self.assertEqual(client.post("/api/auth/dev-login", json={"ticket": person},
                                     headers=PROXIED).status_code, 404)
        self.assertEqual(client.get("/api/me").status_code, 401)
        # a forged service ticket (another key) is refused the same way as any bad link
        forged = self.ticket(jti=si.service_jti(si.SERVICE_WALK),
                             secret="another-secret-" + "y" * 32)
        self.assertEqual(self.code(self.sign_in(client, forged, 403)), "access_link_refused")

    def test_the_dev_mode_sign_in_also_refuses_a_persons_ticket(self):
        client = TestClient(self.dev_app(), base_url="http://testserver")
        self.assertEqual(self.code(self.sign_in(client, self.ticket(), 403)),
                         "service_ticket_required")
        self.sign_in(client, self.walk_ticket())
        self.assertEqual(client.get("/api/me").status_code, 200)


class WalkSession(ServiceLoginFixture):
    def test_the_walk_uses_the_app_as_the_owner_and_never_reaches_outside(self):
        app = self.entra_app()
        client = TestClient(app, base_url="http://testserver")
        with self.assertLogs("operator_api.auth", "INFO") as logs:
            self.sign_in(client, self.walk_ticket())
        line = next(json.loads(r.split(":", 2)[2]) for r in logs.output
                    if '"service_login"' in r)
        self.assertEqual((line["service"], line["ok"]), (si.SERVICE_WALK, True))
        me = client.get("/api/me")
        self.assertEqual(me.status_code, 200, me.text)
        # in-app writes are the owner's own (unlike the canary, nothing is refused)
        for method, path, body in (("POST", "/api/memory", {"kind": "fact", "text": "x"}),
                                   ("POST", "/api/briefing/seen", {})):
            got = client.request(method, path, json=body, headers=PROXIED)
            self.assertNotEqual(got.status_code, 403, (path, got.text))
            self.assertNotEqual(got.status_code, 401, (path, got.text))
        # every route that reaches the outside world is refused before it runs, with any
        # body, and the session stays signed in (a route refusal, not a sign-out)
        with self.assertLogs("operator_api.latency", "INFO") as logged:
            for method, template in sorted(sl.WALK_OUTSIDE):
                got = client.request(method, concrete(template), json={}, headers=PROXIED)
                self.assertEqual((got.status_code, self.code(got)),
                                 (403, "ops_walk_outside_refused"), (method, template))
                self.assertNotIn("x-plx-session", {k.lower() for k in got.headers})
        lines = [json.loads(r.split(":", 2)[2]) for r in logged.output]
        self.assertEqual(len(lines), len(sl.WALK_OUTSIDE))
        self.assertTrue(all(l.get("service") == si.SERVICE_WALK and l["status"] == 403
                            for l in lines), lines)
        self.assertEqual(client.get("/api/me").status_code, 200)

    def test_every_write_route_is_classified_so_a_new_one_cannot_slip_through(self):
        app = self.entra_app()
        served = write_routes(app)
        public = {r for r in PUBLIC_ROUTES if r[0] not in READS}
        unclassified = served - sl.WALK_OUTSIDE - sl.WALK_INSIDE - public
        self.assertEqual(unclassified, set(),
                         "classify each in operator_api/service_login.py: WALK_OUTSIDE if it "
                         "sends, approves, executes, uploads or switches live work on")
        self.assertEqual(sl.WALK_OUTSIDE & sl.WALK_INSIDE, set())
        # no stale entry: each names a route the app serves
        self.assertEqual((sl.WALK_OUTSIDE | sl.WALK_INSIDE) - served, set())
        # and an unclassified write is refused at run time, a read never
        self.assertEqual(sl.walk_refusal("POST", "/api/a-new-route"),
                         "ops_walk_route_unclassified")
        self.assertEqual(sl.walk_refusal("PUT", None), "ops_walk_route_unclassified")
        self.assertIsNone(sl.walk_refusal("GET", "/api/a-new-route"))
        # 12-09 walk D2: Home says which tiles are on screen, so their answers refresh; the
        # walk was refused it (403) because the tile routes were never classified
        self.assertIsNone(sl.walk_refusal("POST", "/api/tiles/seen"))

    def test_the_walk_is_its_readers_own_session_named_on_what_it_records(self):
        walk = si.employee_session(self.resolver(), channel=si.CHANNEL_CONSOLE,
                                   ticket=self.walk_ticket(), secret=SECRET,
                                   client="plx-workbench-app")
        self.assertEqual((walk.walk, walk.canary, walk.service, walk.client),
                         (True, False, si.SERVICE_WALK, si.WALK_CLIENT))
        self.assertEqual(walk.intent_identity(walk.actor)["act"][0]["client"], si.WALK_CLIENT)


class WalkReachesNothingOutside(ServiceLoginFixture):
    """Judged by what a route calls, not by its name: every write route the app serves, with
    every value of its enum fields, called as the walk, reaches no outside-acting code."""

    def test_no_write_route_reaches_outside_acting_code(self):
        reached = []
        patches = []
        for module, cls, name in DEEP_SINKS:
            patches.append(mock.patch(
                f"{module}.{cls}.{name}", autospec=True,
                side_effect=lambda *a, _n=f"{cls}.{name}", **k: reached.append(_n)))
        patches.append(mock.patch("integrations.teams_delegated.begin",
                                  side_effect=lambda *a, **k: reached.append("teams.begin")))
        # a matter id names a legacy item: its twins delegate to the item handlers
        patches.append(mock.patch("operator_api.assist_routes._matter",
                                  return_value={"legacy": "it1", "owner": "o"}))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        app = self.entra_app()
        client = TestClient(app, base_url="http://testserver", raise_server_exceptions=False)
        self.sign_in(client, self.walk_ticket())
        public = {r for r in PUBLIC_ROUTES if r[0] not in READS}
        calls = 0
        for route in app.routes:
            for method in sorted(getattr(route, "methods", None) or ()):
                if method in READS or (method, route.path) in public \
                        or route.path == "/api/auth/logout":
                    continue
                for body in bodies(route):
                    got = client.request(method, concrete(route.path), json=body,
                                         headers=PROXIED)
                    calls += 1
                    self.assertEqual(reached, [], (method, route.path, body, got.status_code))
        self.assertGreater(calls, len(sl.WALK_INSIDE))
        self.assertEqual(client.get("/api/me").status_code, 200)   # still signed in

    def test_every_outside_acting_backend_method_refuses_the_walk_at_its_source(self):
        import operator_api.backend  # noqa: F401 - every mixin, so every sink is registered
        from operator_api.errors import UserFacing
        self.assertLessEqual(SINK_METHODS, set(sl.OUTSIDE_SINKS))
        walk = self.walk_reader()
        for name, method in sl.OUTSIDE_SINKS.items():
            with self.assertRaises(UserFacing, msg=name) as caught:
                method(None, walk, "x1", None)      # refused before the method runs
            self.assertEqual((caught.exception.code, caught.exception.status),
                             ("ops_walk_outside_refused", 403), name)

    def test_each_matter_twin_is_judged_as_its_item_route(self):
        from operator_api import assist_routes as ar
        from operator_api import models as m
        from operator_api.errors import UserFacing
        walk = self.walk_reader()
        backend = mock.Mock()
        with mock.patch.object(ar, "_matter", return_value={"legacy": "it1", "owner": "o"}), \
                mock.patch.object(ar, "_bump_assist_drafts"):
            # accept on a legacy-backed matter runs the item's actions: refused at the source,
            # before the item handler; reject and snooze are the walk's
            with self.assertRaises(UserFacing) as caught:
                ar.decide_matter(backend, walk, "a" * 24,
                                 m.AutopilotDecisionRequest(decision="accept"))
            self.assertEqual(caught.exception.code, "ops_walk_outside_refused")
            backend.autopilot_decide.assert_not_called()
            ar.decide_matter(backend, walk, "a" * 24,
                             m.AutopilotDecisionRequest(decision="reject"))
            backend.autopilot_decide.assert_called_once()
        # and the route table agrees with each twin's item route
        twins = {(meth, path.replace("{item_id:matter}", "{item_id}"))
                 for meth, path in sl.WALK_OUTSIDE | sl.WALK_INSIDE if ":matter}" in path}
        self.assertEqual({t for t in twins if t[1].endswith("/draft")},
                         {("POST", "/api/autopilot/items/{item_id}/draft")})
        for method, item_path in twins - {("POST", "/api/autopilot/items/{item_id}/draft")}:
            matter_path = item_path.replace("{item_id}", "{item_id:matter}")
            self.assertEqual(sl.walk_refusal(method, matter_path),
                             sl.walk_refusal(method, item_path), item_path)

    def test_the_walk_never_arms_work_that_would_run_by_itself(self):
        client = TestClient(self.entra_app(), base_url="http://testserver",
                            raise_server_exceptions=False)
        self.sign_in(client, self.walk_ticket())
        for method, path, body in (
                ("POST", "/api/assist/workflows", {"instruction": "x", "autonomy_mode": "auto"}),
                ("PATCH", "/api/assist/workflows/w1", {"autonomy_mode": "auto"})):
            got = client.request(method, path, json=body, headers=PROXIED)
            self.assertEqual((got.status_code, self.code(got)),
                             (403, "ops_walk_outside_refused"), path)


class SwitchAndLifetime(ServiceLoginFixture):
    def test_the_kill_switch_refuses_sign_in_and_ends_open_sessions(self):
        client = TestClient(self.entra_app(), base_url="http://testserver")
        self.sign_in(client, self.walk_ticket())
        self.assertEqual(client.get("/api/me").status_code, 200)
        self.set_switch("ops_walk=off\nops_canary=on\n")
        got = client.get("/api/me")
        self.assertEqual((got.status_code, self.code(got)), (403, "service_off"))
        self.assertEqual(self.code(self.sign_in(client, self.walk_ticket(), 403)),
                         "service_off")
        # the canary is switched on its own line
        self.sign_in(TestClient(client.app, base_url="http://testserver"),
                     self.ticket(jti=si.service_jti(si.SERVICE_CANARY)))
        # fail closed: a file not root's (the default owner) is off, whatever it says
        if os.getuid() != 0:
            self.assertTrue(sl.Switch(str(self.switch_path), owner_uid=os.getuid())
                            .enabled(si.SERVICE_CANARY))
            self.assertFalse(sl.Switch(str(self.switch_path)).enabled(si.SERVICE_CANARY))
        # fail closed: no file, or one others may write, is off for every service
        for broken in ("missing", "writable"):
            if broken == "missing":
                self.switch_path.unlink()
            else:
                self.set_switch("ops_walk=on\n", mode=0o666)
            self.assertEqual(self.code(self.sign_in(client, self.walk_ticket(), 403)),
                             "service_off", broken)
        # on again: served again
        self.set_switch("ops_walk=on\n")
        fresh = TestClient(client.app, base_url="http://testserver")
        self.sign_in(fresh, self.walk_ticket())
        self.assertEqual(fresh.get("/api/me").status_code, 200)

    def test_the_switch_also_holds_in_dev_mode(self):
        client = TestClient(self.dev_app(), base_url="http://testserver")
        self.sign_in(client, self.walk_ticket())
        self.set_switch("")
        self.assertEqual(self.code(client.get("/api/me")), "service_off")

    def test_the_tickets_lifetime_bounds_the_session(self):
        with self.assertRaises(ValueError):   # 8 hours at most
            self.walk_ticket(ttl_seconds=8 * 60 * 60 + 1)
        client = TestClient(self.entra_app(), base_url="http://testserver")
        got = self.sign_in(client, self.walk_ticket(ttl_seconds=60 * 60))
        cookie = got.headers["set-cookie"]
        self.assertLessEqual(int(re.search(r"Max-Age=(\d+)", cookie).group(1)), 60 * 60)
        self.assertEqual(client.get("/api/me").status_code, 200)
        later = time.time() + 60 * 60 + 5
        with mock.patch("operating.session_identity.time.time", return_value=later):
            self.assertEqual(client.get("/api/me").status_code, 401)
        # a ticket already expired never signs in
        old = self.walk_ticket(now=int(time.time()) - 2 * 60 * 60, ttl_seconds=60 * 60)
        self.assertEqual(self.code(self.sign_in(client, old, 403)), "access_link_refused")


if __name__ == "__main__":
    import unittest
    unittest.main()
