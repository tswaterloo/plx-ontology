"""Microsoft-mode refusals at the API boundary (12-15 "sign in again way too often"): a
permission input that failed for a moment is "try again" (503, the session kept), never
"no Workbench access" (403, the session forgotten); a real refusal stays a refusal; and every
refusal's code (never a token or identity) reaches the journal, counted, without flooding it.

isolated-fixture: a generated RSA key, a fixture policy and Portal snapshot; no Entra, no network.
"""
from __future__ import annotations

import json
import logging
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from fastapi.testclient import TestClient

from operating import session_identity as si
from operating.employee_permissions import (EmployeePermissionPolicy, EmployeePermissionResolver,
                                            PortalAccessSnapshot)
from operating.oidc_auth import EntraResource, StaticJwks
from operating.tests import test_mcp_http_host as door
from operating.tests.test_session_identity import (EMAIL_A, OID_A, OID_GONE, TID, identity_files,
                                                   user_row)
from operator_api import auth as auth_module
from operator_api.app import create_app
from operator_api.auth import EntraAuth, RefusalLog
from operator_api.mock import MockBackend


class Outage:
    """The Portal access read, switchable to a provider outage (it raises)."""

    def __init__(self, snapshot: PortalAccessSnapshot) -> None:
        self.snapshot, self.down = snapshot, False

    def __call__(self, principal):
        if self.down:
            raise OSError("portal read failed")
        return self.snapshot(principal)


class EntraRefusals(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        policy, snapshot = identity_files(root / "id", users=[user_row(OID_A, EMAIL_A, "MANAGER")])
        self.portal = Outage(PortalAccessSnapshot(snapshot))
        resolver = EmployeePermissionResolver(EmployeePermissionPolicy.from_file(policy), self.portal)
        resource = EntraResource(TID, frozenset({door.AUDIENCE}), door.SCOPE,
                                 "http://127.0.0.1:8765/", StaticJwks(door.jwks(door.KEY)))
        guard = si.replay_guard_for(root / "guard")
        self.client = TestClient(create_app(MockBackend(), EntraAuth(resource, resolver, guard)))
        self.refusals = RefusalLog(clock=lambda: self.now)
        self.now = 1000.0
        patch = mock.patch.object(auth_module, "REFUSALS", self.refusals)
        patch.start()
        self.addCleanup(patch.stop)

    def me(self, bearer):
        return self.client.get("/api/me", headers={"Authorization": f"Bearer {bearer}"})

    def test_an_outage_is_try_again_and_a_refusal_stays_a_refusal(self):
        good = door.token(door.KEY, door.claims(OID_A))
        self.assertEqual(self.me(good).status_code, 200)

        self.portal.down = True
        with self.assertLogs("operator_api.auth", logging.WARNING) as logged:
            held = self.me(good)
        self.assertEqual((held.status_code, held.json()["error"]["code"]),
                         (503, "access_check_unavailable"))
        self.assertEqual(held.headers.get("retry-after"), "2")
        # not a refused session: the app keeps what it read and its sign-in
        self.assertIsNone(held.headers.get("x-plx-session"))
        # ... and it still serves nothing
        self.assertNotIn("principal", held.json())
        self.portal.down = False
        self.assertEqual(self.me(good).status_code, 200)

        # a person with no Portal row is refused, as before: no access, session refused
        gone = self.me(door.token(door.KEY, door.claims(OID_GONE)))
        self.assertEqual((gone.status_code, gone.json()["error"]["code"]),
                         (403, "no_workbench_access"))
        self.assertEqual(gone.headers.get("x-plx-session"), "refused")
        # an expired token: the session has ended (401)
        now = int(time.time())
        expired = self.me(door.token(door.KEY, door.claims(OID_A, iat=now - 7200, nbf=now - 7200,
                                                           exp=now - 60)))
        self.assertEqual((expired.status_code, expired.json()["error"]["code"]),
                         (401, "sign_in_required"))
        lines = [json.loads(r.split(":", 2)[2]) for r in logged.output]
        self.assertEqual([(x["kind"], x["reason"], x["status"]) for x in lines],
                         [("access_unresolved", "portal_access_unavailable", 503)])

    def test_every_refusal_is_counted_by_code_never_by_token_and_never_floods(self):
        now = int(time.time())
        dead = door.token(door.KEY, door.claims(OID_A, iat=now - 7200, nbf=now - 7200, exp=now - 60))
        unknown_key = door.token(door.OTHER_KEY, door.claims(OID_A),
                                 {"alg": "RS256", "typ": "JWT", "kid": "rotated-key"})
        with self.assertLogs("operator_api.auth", logging.WARNING) as logged:
            for _ in range(5):
                self.assertEqual(self.me(dead).status_code, 401)
            self.assertEqual(self.me(unknown_key).status_code, 401)
            self.now += 61   # the next minute: one line carrying how many since the last
            self.assertEqual(self.me(dead).status_code, 401)
        lines = [json.loads(r.split(":", 2)[2]) for r in logged.output]
        self.assertEqual([(x["reason"], x["count"]) for x in lines],
                         [("token_expired", 1), ("token_key_unknown", 1), ("token_expired", 5)])
        text = "\n".join(logged.output)
        for secret in (dead, unknown_key, dead.split(".")[1], OID_A, EMAIL_A, TID):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
