"""The Team page is leadership only: every Team read (``/api/team``,
``/api/team/{key}``, ``/api/workload``, ``/api/workload/grants`` GET and POST) is 403 for a staff
reader and served to the owner-open reader and to a reader ``PLX_TEAM_LEADERS`` names; a view-as
session is never a leader; ``/api/me`` says ``team_leader``. Decided by the server from the
signed-in session (the app hiding the page is not the control).

SYNTHETIC sessions on the mock backend. Evidence: ``isolated-fixture``."""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api import team_access
from operator_api.app import create_app
from operator_api.auth import DevAuth
from operator_api.mock import MockBackend

OWNER = ("owner@petrasoap.com", "11111111-1111-4111-8111-111111111111")
STAFF = ("staff@petrasoap.com", "22222222-2222-4222-8222-222222222222")
NAMED = ("ops.director@petrasoap.com", "33333333-3333-4333-8333-333333333333")
ROUTES = [("GET", "/api/team"), ("GET", "/api/team/somekey"), ("GET", "/api/workload"),
          ("GET", "/api/workload/grants"), ("POST", "/api/workload/grants")]


def client_for(backend, who) -> TestClient:
    session = fixture_session("plx", ["staff:demo"], channel=CHANNEL_CONSOLE,
                              subject_email=who[0], subject_oid=who[1])
    client = TestClient(create_app(backend, DevAuth(lambda: session, mode="mock"),
                                   secure_cookie=False), base_url="http://testserver")
    assert client.post("/api/auth/dev-login", json={}).status_code == 200
    return client


class LeadershipOnly(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = MockBackend()
        self.backend._is_owner = lambda reader: reader.session.subject_oid == OWNER[1]

    def call(self, client, method, path):
        if method == "POST":
            return client.post(path, json={"teams": {}, "managers": {}})
        return client.get(path)

    def test_a_staff_reader_is_refused_every_team_read(self) -> None:
        with mock.patch.dict(os.environ, {team_access.LEADERS_ENV: NAMED[0]}):
            c = client_for(self.backend, STAFF)
            for method, path in ROUTES:
                r = self.call(c, method, path)
                self.assertEqual(r.status_code, 403, (method, path, r.text))
                self.assertEqual(r.json()["error"]["code"], "team_leadership_only")
                self.assertNotIn("people", r.json())
            self.assertFalse(c.get("/api/me").json()["team_leader"])

    def test_the_owner_and_a_named_leader_are_served(self) -> None:
        with mock.patch.dict(os.environ, {team_access.LEADERS_ENV: f"{NAMED[1]}, someone@else.com"}):
            for who in (OWNER, NAMED):
                c = client_for(self.backend, who)
                r = c.get("/api/team")
                self.assertEqual(r.status_code, 200, (who, r.text))
                self.assertTrue(c.get("/api/me").json()["team_leader"])
                self.assertNotEqual(c.get("/api/workload").status_code, 403)

    def test_no_list_means_owner_only_and_view_as_is_never_a_leader(self) -> None:
        with mock.patch.dict(os.environ, {team_access.LEADERS_ENV: ""}):
            self.assertEqual(client_for(self.backend, NAMED).get("/api/team").status_code, 403)
        viewing = types.SimpleNamespace(session=types.SimpleNamespace(view_as=True, subject_oid=OWNER[1]))
        self.assertFalse(team_access.is_leader(self.backend, viewing))

        def broken(_reader):
            raise RuntimeError("undecidable")
        self.backend._is_owner = broken
        self.assertEqual(client_for(self.backend, OWNER).get("/api/team").status_code, 403)


if __name__ == "__main__":
    unittest.main()
