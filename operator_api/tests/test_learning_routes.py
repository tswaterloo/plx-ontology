"""API tests for GET /api/assist/learning-health (operator_api.learning_routes)."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from fastapi.testclient import TestClient

from operator_api import learning_routes as lr
from operator_api import route_budgets as rb
from operator_api import service_login as sl
from operator_api.app import MEASURE_ROUTES, create_app
from operator_api.auth import DevAuth, Reader, fixture_identity
from operator_api.errors import UserFacing
from operator_api.mock import MockBackend


SAMPLE_SNAPSHOT = {
    "schema": "assist.nightly_score.v1",
    "as_of": "2026-12-02T05:00:00+00:00",
    "window_days": 7,
    "totals": {
        "kind_matched": 117,
        "kind_total": 212,
        "kind_score": "117 of 212",
        "recipient_matched": 12,
        "recipient_total": 25,
        "recipient_score": "12 of 25",
        "no_real_act_yet": 31,
        "real_acts": 2664,
        "anticipated_acts": 198,
        "anticipation_score": "198 of 2664",
        "anticipation_rate": 0.0743,
        "accepted_unchanged": 0,
        "edited": 0,
        "rejected": 0,
        "judged_total": 0,
        "accept_unchanged_rate": None,
        "promotion_eligible": False,
    },
    "by_kind": {},
    "by_person": {
        "alex@example.com": {
            "kind_matched": 14,
            "kind_total": 20,
            "kind_score": "14 of 20",
            "recipient_matched": 5,
            "recipient_total": 8,
            "recipient_score": "5 of 8",
            "no_real_act_yet": 3,
            "real_acts": 100,
            "anticipated_acts": 12,
            "anticipation_score": "12 of 100",
            "anticipation_rate": 0.12,
            "accepted_unchanged": 16,
            "edited": 1,
            "rejected": 0,
            "judged_total": 17,
            "accept_unchanged_rate": 0.9412,
            "promotion_eligible": True,
        },
        "sam@example.com": {
            "kind_matched": 99,
            "kind_total": 110,
            "kind_score": "99 of 110",
            "recipient_matched": 7,
            "recipient_total": 10,
            "recipient_score": "7 of 10",
            "no_real_act_yet": 1,
            "real_acts": 500,
            "anticipated_acts": 80,
            "anticipation_score": "80 of 500",
            "anticipation_rate": 0.16,
            "accepted_unchanged": 0,
            "edited": 0,
            "rejected": 0,
            "judged_total": 0,
            "accept_unchanged_rate": None,
            "promotion_eligible": False,
        },
    },
    "unmatched_real_acts": 2466,
    "no_real_act_yet": 31,
    "not_measured": [],
}


class _LearningTestBackend(MockBackend):
    def __init__(self, state_dir: Path | None = None, *, is_owner: bool = False, routine_counts=None):
        super().__init__()
        self.state_dir = state_dir
        self._owner_flag = is_owner
        self._routine_counts = routine_counts

    def _is_owner(self, reader) -> bool:
        return self._owner_flag

    def learning_routine_counts(self, reader, *, scope, person_ids):
        if callable(self._routine_counts):
            return self._routine_counts(reader, scope=scope, person_ids=person_ids)
        return self._routine_counts


class LearningRoutesTests(unittest.TestCase):
    def _client(
        self,
        *,
        email: str = "alex@example.com",
        backend: MockBackend | None = None,
        login: bool = True,
    ) -> TestClient:
        base_session = fixture_identity("plx", ["staff:analyst"])()
        session = dataclasses.replace(
            base_session,
            email=email,
            identities=tuple(base_session.identities) + (email,),
        )
        auth = DevAuth(lambda: session, mode="mock")
        app = create_app(backend or MockBackend(), auth, secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        if login:
            resp = client.post("/api/auth/dev-login", json={})
            self.assertEqual(resp.status_code, 200)
        return client

    def _write_snapshot(self, state_dir: Path, payload) -> None:
        p = state_dir / "assist" / "nightly-score.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, str):
            p.write_text(payload, encoding="utf-8")
        else:
            p.write_text(json.dumps(payload), encoding="utf-8")

    def test_requires_authentication(self):
        client = self._client(login=False)
        resp = client.get("/api/assist/learning-health")
        self.assertEqual(resp.status_code, 401)

    def test_missing_snapshot_returns_honest_not_measured(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = _LearningTestBackend(Path(tmp), is_owner=False)
            client = self._client(email="alex@example.com", backend=backend)
            resp = client.get("/api/assist/learning-health")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "not_measured")
            self.assertEqual(data["scope"], "me")
            self.assertFalse(data["can_view_company"])
            self.assertEqual(data["promotion_gate"]["mode"], "shadow")
            self.assertEqual(data["promotion_gate"]["judged_total"], 0)
            self.assertIn("nightly_score_missing", data["not_measured_reasons"])

    def test_corrupt_snapshot_returns_not_measured_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._write_snapshot(state, "{not valid json")
            backend = _LearningTestBackend(state, is_owner=False)
            client = self._client(email="alex@example.com", backend=backend)
            resp = client.get("/api/assist/learning-health")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "not_measured")
            self.assertIn("nightly_score_unreadable", data["not_measured_reasons"])

    def test_regular_staff_reads_only_own_metrics_and_cannot_read_company_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._write_snapshot(state, SAMPLE_SNAPSHOT)
            seen_scopes: list[tuple[str, list[str]]] = []

            def fake_routines(_reader, *, scope, person_ids):
                seen_scopes.append((scope, list(person_ids)))
                return {
                    "available": True,
                    "total_candidates": 9,
                    "promoted_count": 2,
                    "chain_count": 6,
                    "clock_count": 3,
                }

            backend = _LearningTestBackend(state, is_owner=False, routine_counts=fake_routines)
            client = self._client(email="alex@example.com", backend=backend)

            me_resp = client.get("/api/assist/learning-health")
            self.assertEqual(me_resp.status_code, 200)
            data = me_resp.json()
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["scope"], "me")
            self.assertFalse(data["can_view_company"])
            self.assertEqual(data["metrics"]["kind_score"], "14 of 20")
            self.assertEqual(data["metrics"]["recipient_score"], "5 of 8")
            self.assertEqual(data["metrics"]["anticipation_score"], "12 of 100")
            self.assertEqual(data["metrics"]["anticipation_rate"], 0.12)
            self.assertEqual(data["metrics"]["judged_total"], 17)
            self.assertTrue(data["metrics"]["promotion_eligible"])
            self.assertEqual(data["promotion_gate"]["mode"], "eligible")
            self.assertEqual(data["routines"]["total_candidates"], 9)
            self.assertEqual(data["routines"]["promoted_count"], 2)
            self.assertEqual(data["routines"]["chain_count"], 6)
            self.assertEqual(data["routines"]["clock_count"], 3)
            self.assertIsNone(data["people_measured"])
            # Never leaks another colleague's private stats
            self.assertNotIn("sam@example.com", json.dumps(data))
            self.assertEqual(seen_scopes[0][0], "me")
            self.assertIn("alex@example.com", seen_scopes[0][1])

            # Regular staff requesting company totals gets 403
            comp_resp = client.get("/api/assist/learning-health?scope=company")
            self.assertEqual(comp_resp.status_code, 403)

    def test_full_access_owner_can_read_company_totals_and_shadow_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._write_snapshot(state, SAMPLE_SNAPSHOT)
            backend = _LearningTestBackend(
                state,
                is_owner=True,
                routine_counts={
                    "available": True,
                    "total_candidates": 42,
                    "promoted_count": 3,
                    "chain_count": 28,
                    "clock_count": 14,
                },
            )
            client = self._client(email="owner@example.com", backend=backend)

            # Default scope='me' for owner with no direct by_person row reports honest not_measured + can_view_company=True
            me_resp = client.get("/api/assist/learning-health")
            self.assertEqual(me_resp.status_code, 200)
            me_data = me_resp.json()
            self.assertEqual(me_data["status"], "not_measured")
            self.assertTrue(me_data["can_view_company"])
            self.assertIn("no_activity_for_reader", me_data["not_measured_reasons"])

            # Explicit scope='company' returns live company totals
            comp_resp = client.get("/api/assist/learning-health?scope=company")
            self.assertEqual(comp_resp.status_code, 200)
            data = comp_resp.json()
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["scope"], "company")
            self.assertTrue(data["can_view_company"])
            self.assertEqual(data["metrics"]["anticipation_score"], "198 of 2664")
            self.assertEqual(data["metrics"]["kind_score"], "117 of 212")
            self.assertEqual(data["metrics"]["recipient_score"], "12 of 25")
            self.assertEqual(data["promotion_gate"]["mode"], "shadow")
            self.assertEqual(data["promotion_gate"]["judged_total"], 0)
            self.assertFalse(data["promotion_gate"]["eligible"])
            self.assertEqual(data["people_measured"], 2)
            self.assertEqual(data["unmatched_real_acts"], 2466)
            self.assertEqual(data["routines"]["total_candidates"], 42)
            self.assertEqual(data["routines"]["promoted_count"], 3)

    def test_routine_store_failure_fails_soft_without_breaking_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._write_snapshot(state, SAMPLE_SNAPSHOT)

            def broken_routines(_reader, *, scope, person_ids):
                raise RuntimeError("pg down")

            backend = _LearningTestBackend(state, is_owner=False, routine_counts=broken_routines)
            client = self._client(email="alex@example.com", backend=backend)
            resp = client.get("/api/assist/learning-health")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "ok")
            self.assertFalse(data["routines"]["available"])
            self.assertEqual(data["routines"]["total_candidates"], 0)

    def test_view_as_session_cannot_access_company_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._write_snapshot(state, SAMPLE_SNAPSHOT)
            backend = _LearningTestBackend(state, is_owner=True)
            fake_session = SimpleNamespace(
                view_as=True,
                email="alex@example.com",
                identities=("alex@example.com",),
                principals=("staff:analyst",),
            )
            who = Reader(session=fake_session, mode="mock", display_name="Alex Demo", email="alex@example.com")  # type: ignore[arg-type]
            with self.assertRaises(UserFacing) as ctx:
                lr.build_learning_health(backend, who, scope="company")
            self.assertEqual(ctx.exception.status, 403)
            me = lr.build_learning_health(backend, who, scope="me")
            self.assertFalse(me.can_view_company)
            self.assertEqual(me.status, "ok")
            self.assertEqual(me.metrics.kind_score, "14 of 20")

    def test_route_registered_in_measure_budgets_and_walk_reads(self):
        self.assertIn("/api/assist/learning-health", MEASURE_ROUTES)
        self.assertIn("/api/assist/learning-health", rb.ROUTES)
        self.assertIsNone(sl.walk_refusal("GET", "/api/assist/learning-health"))


if __name__ == "__main__":
    unittest.main()
