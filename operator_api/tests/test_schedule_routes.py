"""API & security tests for GET /api/schedule/overview (`operator_api.schedule_routes`)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from types import SimpleNamespace
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from operating.schedule_productivity import build_schedule_productivity_overview
from operator_api.app import MEASURE_ROUTES, create_app, service_route
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend
from operator_api import service_login as sl


def _make_client(backend: object, *, principals: list[str] | None = None, sign_in: bool = True) -> TestClient:
    auth = DevAuth(fixture_identity("plx", principals or ["staff:operations"]), mode="mock")
    app = create_app(backend, auth, secure_cookie=False)
    client = TestClient(app, base_url="http://testserver")
    if sign_in:
        resp = client.post("/api/auth/dev-login", json={})
        assert resp.status_code == 200, resp.text
    return client


class TestScheduleOverviewContractAndMock(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = MockBackend()
        self.client = _make_client(self.backend, sign_in=False)

    def test_requires_auth_and_returns_measured_mock_payload(self) -> None:
        self.assertEqual(self.client.get("/api/schedule/overview").status_code, 401)
        signed = _make_client(self.backend)
        resp = signed.get("/api/schedule/overview")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        body = resp.json()

        self.assertEqual(body["as_of"], "2026-12-02")
        self.assertEqual(body["mc_goals_url"], "https://mc.plxcustomer.io/goals")
        # a BC pilot PO (PO-88499) is read like any other: its class is a column, no exclusion
        blocker_ids = {b["blocker_id"] for b in body["blockers"]}
        self.assertIn("po:PO-88412", blocker_ids)
        self.assertIn("po:PO-88499", blocker_ids)
        # Vince's currency order fields & missing required_date count
        ob = body["open_backlog"]
        self.assertEqual(ob["usd_amount"], "48500.00")
        self.assertEqual(ob["cad_amount"], "31200.00")
        self.assertEqual(ob["functional_currency"], "CAD")
        self.assertEqual(ob["functional_cad_amount"], "91825.00")  # 31200 + 48500 * 1.25
        self.assertEqual(ob["applied_usd_to_cad_rate"], "1.250000")
        self.assertEqual(ob["missing_required_date_count"], 1)
        self.assertEqual(ob["past_required_date_count"], 1)

    def test_filters_pagination_and_422_on_bad_category(self) -> None:
        signed = _make_client(self.backend)
        r_po = signed.get("/api/schedule/overview", params={"category": "material_po"})
        self.assertEqual(r_po.status_code, 200)
        self.assertTrue(all(b["category"] == "material_po" for b in r_po.json()["blockers"]))

        r_area = signed.get("/api/schedule/overview", params={"area": "harbor"})
        self.assertEqual(r_area.status_code, 200)
        self.assertGreaterEqual(len(r_area.json()["blockers"]), 1)

        r_page = signed.get("/api/schedule/overview", params={"limit": 1, "offset": 0})
        self.assertEqual(r_page.status_code, 200)
        self.assertEqual(len(r_page.json()["blockers"]), 1)
        self.assertTrue(r_page.json()["has_more"])

        r_bad = signed.get("/api/schedule/overview", params={"category": "unknown_cat"})
        self.assertEqual(r_bad.status_code, 422)
        self.assertEqual(signed.get("/api/schedule/overview", params={"group": "archived"}).status_code, 422)

    def test_production_sections_and_stale_group(self) -> None:
        signed = _make_client(self.backend)
        body = signed.get("/api/schedule/overview").json()
        self.assertEqual(body["group"], "active")
        # The made batch QC has not released ranks first and names the order it blocks.
        self.assertEqual(body["blockers"][0]["blocker_id"], "qc:B-399")
        self.assertEqual(body["blockers"][0]["impact"], "Blocks a customer shipment")
        self.assertEqual(body["qc_holds"][0]["blocked_orders"], ["SO-91001 Summit Retail Group"])
        # An unmade Allocated batch saying On-Hold is open plan, not a QC hold.
        self.assertEqual(body["throughput"]["production"]["active_holds"], 0)
        self.assertEqual(body["throughput"]["progress"]["runs_done_7d"], 9)
        rs = body["run_summary"]
        self.assertEqual((rs["week_start"], rs["week_end"], rs["this_week"], rs["this_week_done"]),
                         ("2026-11-30", "2026-12-06", 3, 1))
        run = next(r for r in body["runs"] if r["code"] == "AO-90337A")
        self.assertEqual(run["verdict"], "waiting")
        self.assertTrue(run["open_url"].startswith("/source?handle="))
        self.assertEqual(body["inbound"]["open_pos"], 2)
        self.assertEqual(body["orders_total"], len(body["orders"]))
        stale = signed.get("/api/schedule/overview", params={"group": "stale"}).json()
        self.assertEqual(stale["group"], "stale")
        self.assertEqual(stale["total"], body["blocker_summary"]["stale_blockers"])
        self.assertEqual([b["blocker_id"] for b in stale["blockers"]], ["planner:pln-120"])
        self.assertNotIn("planner:pln-120", {b["blocker_id"] for b in body["blockers"]})

    def test_allowed_for_ops_measure_and_ops_walk(self) -> None:
        self.assertIn("/api/schedule/overview", MEASURE_ROUTES)
        measure_sess = SimpleNamespace(measure=True)
        self.assertTrue(service_route(measure_sess, "GET", "/api/schedule/overview"))
        self.assertFalse(service_route(measure_sess, "POST", "/api/schedule/overview"))
        self.assertIsNone(sl.walk_refusal("GET", "/api/schedule/overview"))


class TestScheduleOverviewGuardedDoorAndCache(unittest.TestCase):
    def _make_door_backend(self, *, stamp_ref: list[str], undecided: bool = False):
        class _FakeDoors:
            def decide(self, who):
                return None

            def get(self, who):
                if undecided:
                    return None
                grant = f"grant-{who.key}"
                return (SimpleNamespace(grant=grant, decided={"ok": True}), "postgresql:///fake", {"plx.reader_audience": "[]"})

            def decide_now(self, who):
                return self.get(who)

            def access_mark(self, who):
                return f"mark-{who.key}"

            def stamp(self):
                return stamp_ref[0]

        class _FakeBackend(MockBackend):
            is_mock = False

            def __init__(self) -> None:
                super().__init__()
                self.doors = _FakeDoors()

        return _FakeBackend()

    def test_fail_closed_503_when_door_undecided(self) -> None:
        backend = self._make_door_backend(stamp_ref=["s1"], undecided=True)
        client = _make_client(backend)
        resp = client.get("/api/schedule/overview")
        self.assertEqual(resp.status_code, 503)

    def test_guarded_scoped_read_and_per_reader_cache_isolation(self) -> None:
        stamp_ref = ["stamp-1"]
        backend = self._make_door_backend(stamp_ref=stamp_ref)

        # Share one app instance across two distinct readers so cache isolation is directly tested
        class _SwitchAuth(DevAuth):
            def __init__(self) -> None:
                super().__init__(fixture_identity("plx", ["staff:operations"]), mode="mock")

        auth = _SwitchAuth()
        app = create_app(backend, auth, secure_cookie=False)
        client_a = TestClient(app, base_url="http://testserver")
        self.assertEqual(client_a.post("/api/auth/dev-login", json={}).status_code, 200)

        calls: list[str] = []

        @contextmanager
        def _fake_conn():
            yield SimpleNamespace()

        fake_pool = SimpleNamespace(connection=_fake_conn)

        def _fake_scoped_read(pg, door, work, seconds, *, person=False, extra=None, after=None):
            calls.append(f"{door.grant}:{person}")
            biz = {
                "as_of": date(2026, 12, 2),
                "sales_orders": [],
                "sales_order_throughput": {"closed_7d": 5, "closed_prior_7d": 4, "opened_7d": 6, "opened_prior_7d": 5},
                "purchase_orders": [],
                "production_counts": {"open_batches": 3, "active_holds": 1, "by_status": {"Allocated": 3}},
                "tasks": [],
                "task_throughput": {"mc_closed_7d": 7, "mc_closed_prior_7d": 6, "mc_opened_7d": 8, "mc_opened_prior_7d": 5, "planner_closed_7d": 2, "planner_closed_prior_7d": 1, "planner_opened_7d": 1, "planner_opened_prior_7d": 2},
                "mc_projects": [],
                "mc_buckets": [],
                "area_task_aggregates": [],
                "staff": [],
                "fx_rates": [],
            }
            matters_pack = ([], True, None, {"total_active": 0, "stale": 0})
            return biz, matters_pack

        with mock.patch("operating.page_reads.pool_for", return_value=fake_pool), \
             mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=_fake_scoped_read), \
             mock.patch("operating.pg.sql_views.guarded_schema", return_value="biz_sql"):
            # 1st call hits guarded PG
            r1 = client_a.get("/api/schedule/overview")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(len(calls), 1)
            self.assertEqual(r1.json()["throughput"]["tasks"]["closed_7d"], 9)

            # 2nd call hits 60s cache (no extra PG call)
            r2 = client_a.get("/api/schedule/overview")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(len(calls), 1)

            # Door stamp change invalidates cache
            stamp_ref[0] = "stamp-2"
            r3 = client_a.get("/api/schedule/overview")
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(len(calls), 2)

            # ?refresh=1 forces fresh read
            r4 = client_a.get("/api/schedule/overview", params={"refresh": "1"})
            self.assertEqual(r4.status_code, 200)
            self.assertEqual(len(calls), 3)

            # Different reader identity on same app never shares cache with reader A
            auth.identity = fixture_identity("plx", ["staff:quality"])
            client_b = TestClient(app, base_url="http://testserver")
            self.assertEqual(client_b.post("/api/auth/dev-login", json={}).status_code, 200)
            r5 = client_b.get("/api/schedule/overview")
            self.assertEqual(r5.status_code, 200)
            self.assertEqual(len(calls), 4)


if __name__ == "__main__":
    unittest.main()
