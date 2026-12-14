"""Tests for the read-only Genie MCP endpoint (POST /api/mcp)."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend
from operator_api import view_as as va


def _client() -> TestClient:
    app = create_app(
        MockBackend(),
        DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
        secure_cookie=False,
    )
    return TestClient(app, base_url="http://testserver")


def _signed_in() -> TestClient:
    client = _client()
    resp = client.post("/api/auth/dev-login", json={})
    assert resp.status_code == 200, resp.text
    return client


def _rpc(client: TestClient, method: str, params: dict | None = None, req_id: int = 1,
         headers: dict | None = None):
    payload: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    return client.post("/api/mcp", json=payload, headers=headers or {})


class GenieMcpTests(unittest.TestCase):
    def test_unauthenticated_rejected_401(self) -> None:
        client = _client()
        resp = _rpc(client, "initialize")
        self.assertEqual(resp.status_code, 401)
        # Unauthenticated caller with X-PLX-View-As still gets 401 first
        resp_va = _rpc(client, "ping", headers={va.HEADER: "someone@example.com"})
        self.assertEqual(resp_va.status_code, 401)

    def test_view_as_rejected_403(self) -> None:
        client = _signed_in()
        resp = _rpc(client, "ping", headers={va.HEADER: "someone@example.com"})
        self.assertEqual(resp.status_code, 403)

    def test_initialize_and_ping(self) -> None:
        client = _signed_in()
        init_resp = _rpc(client, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(init_resp.status_code, 200)
        body = init_resp.json()
        self.assertEqual(body["id"], 1)
        self.assertIn("protocolVersion", body["result"])
        self.assertIn("tools", body["result"]["capabilities"])
        self.assertIn("resources", body["result"]["capabilities"])

        ping_resp = _rpc(client, "ping", req_id=2)
        self.assertEqual(ping_resp.status_code, 200)
        self.assertEqual(ping_resp.json()["result"], {})

    def test_tools_list_and_resources(self) -> None:
        client = _signed_in()
        tools_resp = _rpc(client, "tools/list")
        self.assertEqual(tools_resp.status_code, 200)
        names = [t["name"] for t in tools_resp.json()["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "genie_sql",
                "genie_list_views",
                "genie_space_context",
                "plx.purchase_order_package",
                "plx.party_relationship_brief",
                "plx.shipment_cost_package",
                "plx.pricing_catalog_brief",
            ],
        )

        res_list = _rpc(client, "resources/list")
        self.assertEqual(res_list.status_code, 200)
        uris = [r["uri"] for r in res_list.json()["result"]["resources"]]
        # no formula catalogue (owner 12-08): Genie reasons over the data with genie_sql
        self.assertNotIn("genie://measures", uris)
        self.assertIn("genie://space", uris)
        gone = _rpc(client, "resources/read", {"uri": "genie://measures"})
        self.assertEqual(gone.json()["error"]["code"], -32602)

        space_read = _rpc(client, "resources/read", {"uri": "genie://space"})
        self.assertEqual(space_read.status_code, 200)
        space_parsed = json.loads(space_read.json()["result"]["contents"][0]["text"])
        self.assertNotIn("measures_count", space_parsed)
        self.assertIn("sample_questions", space_parsed)
        self.assertIn("instructions", space_parsed)

        bad_res = _rpc(client, "resources/read", {"uri": "genie://unknown"})
        self.assertEqual(bad_res.status_code, 200)
        self.assertEqual(bad_res.json()["error"]["code"], -32602)

    def test_genie_space_context_includes_reader_instructions(self) -> None:
        backend = MockBackend()

        class _FakeMemory:
            def list(self, who, decide=None):
                return [
                    {"id": 1, "kind": "instruction", "text": "Fiscal year starts Jan 1."},
                    {"id": 2, "kind": "preference", "text": "Split CAD and USD totals."},
                    {"id": 3, "kind": "commitment", "text": "Call supplier Friday."},
                ]

        backend.memory = _FakeMemory()  # type: ignore[attr-defined]
        app = create_app(
            backend,
            DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        assert client.post("/api/auth/dev-login", json={}).status_code == 200

        resp = _rpc(client, "tools/call", {"name": "genie_space_context", "arguments": {}})
        self.assertEqual(resp.status_code, 200)
        result = resp.json()["result"]
        self.assertFalse(result["isError"])
        data = json.loads(result["content"][0]["text"])
        self.assertEqual(len(data["instructions"]), 2)
        self.assertEqual(data["instructions"][0]["text"], "Fiscal year starts Jan 1.")
        self.assertIsInstance(data["sample_questions"], list)
        self.assertGreaterEqual(data["views_count"], 0)

    def test_no_measure_tool_and_the_views_are_listed(self) -> None:
        client = _signed_in()
        for gone in ("genie_list_measures", "genie_run_measure"):
            m_resp = _rpc(client, "tools/call", {"name": gone, "arguments": {}})
            self.assertEqual(m_resp.json()["error"]["code"], -32601)

        v_resp = _rpc(client, "tools/call", {"name": "genie_list_views", "arguments": {}})
        self.assertEqual(v_resp.status_code, 200)
        v_data = json.loads(v_resp.json()["result"]["content"][0]["text"])
        self.assertIn("views", v_data)

    def test_genie_sql_runs_the_callers_statement_as_the_reader(self) -> None:
        backend = MockBackend()
        calls: list[tuple[str, dict]] = []

        class _FakeView:
            def _call(self, tool: str, arguments: dict) -> dict:
                calls.append((tool, dict(arguments)))
                return {"rows": [{"value": 42}], "sql": arguments.get("sql"), "citations": ["m1"]}

        class _FakeWorker:
            def __init__(self) -> None:
                self.readers: list[object] = []

            def run(self, reader, fn, *, timeout=None):
                self.readers.append(reader)
                return fn(_FakeView())

        worker = _FakeWorker()
        backend.reads = worker  # type: ignore[attr-defined]
        app = create_app(
            backend,
            DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        assert client.post("/api/auth/dev-login", json={}).status_code == 200

        resp = _rpc(
            client,
            "tools/call",
            {
                "name": "genie_sql",
                "arguments": {"sql": "SELECT 42 AS value", "measure": "revenue"},
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(worker.readers), 1)
        self.assertEqual(
            calls,
            [("plx.sql", {"sql": "SELECT 42 AS value"})],   # never a catalogue measure
        )
        result = resp.json()["result"]
        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["rows"], [{"value": 42}])
        self.assertEqual(payload["sql"], "SELECT 42 AS value")   # the caller's own statement

    def test_genie_sql_marks_sql_errors(self) -> None:
        backend = MockBackend()

        class _ErrView:
            def _call(self, tool: str, arguments: dict) -> dict:
                return {"error": {"code": "not_readable", "message": "outside scope"}}

        class _FakeWorker:
            def run(self, reader, fn, *, timeout=None):
                return fn(_ErrView())

        backend.reads = _FakeWorker()  # type: ignore[attr-defined]
        app = create_app(
            backend,
            DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        assert client.post("/api/auth/dev-login", json={}).status_code == 200

        resp = _rpc(client, "tools/call", {"name": "genie_sql", "arguments": {"sql": "SELECT secret FROM x"}})
        self.assertEqual(resp.status_code, 200)
        result = resp.json()["result"]
        self.assertTrue(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["error"]["code"], "not_readable")

    def test_unknown_or_write_tool_and_method_rejected(self) -> None:
        client = _signed_in()
        for bad_tool in ("plx.write", "send_email", "raw_sql", "unknown_tool"):
            resp = _rpc(client, "tools/call", {"name": bad_tool, "arguments": {}})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["error"]["code"], -32601)

        bad_method = _rpc(client, "tools/write", {})
        self.assertEqual(bad_method.status_code, 200)
        self.assertEqual(bad_method.json()["error"]["code"], -32601)

    def test_genie_list_views_uses_reader_door_worker(self) -> None:
        backend = MockBackend()
        calls: list[tuple[str, dict]] = []

        class _FakeView:
            def _call(self, tool: str, arguments: dict) -> dict:
                calls.append((tool, dict(arguments)))
                if arguments.get("describe") is True:
                    return {
                        "views": {
                            "sales_invoices": "Posted sales invoices. Columns: invoice_id, net_amount",
                            "purchase_orders": "Open purchase orders. Columns: po_number, supplier",
                        }
                    }
                return {
                    "views": {
                        "sales_invoices": {
                            "about": "Posted sales invoices.",
                            "columns": {"invoice_id": "text: id", "net_amount": "numeric: net"},
                        }
                    },
                    "sample": {"rows_you_can_read": 5, "rows": [{"invoice_id": "INV-1"}]},
                }

        class _FakeWorker:
            def __init__(self) -> None:
                self.readers: list[object] = []

            def run(self, reader, fn, *, timeout=None):
                self.readers.append(reader)
                return fn(_FakeView())

        worker = _FakeWorker()
        backend.reads = worker  # type: ignore[attr-defined]
        app = create_app(
            backend,
            DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        assert client.post("/api/auth/dev-login", json={}).status_code == 200

        v_resp = _rpc(client, "tools/call", {"name": "genie_list_views", "arguments": {}})
        self.assertEqual(v_resp.status_code, 200)
        self.assertEqual(len(worker.readers), 1)
        v_data = json.loads(v_resp.json()["result"]["content"][0]["text"])
        self.assertEqual([v["name"] for v in v_data["views"]], ["purchase_orders", "sales_invoices"])

        one_resp = _rpc(client, "tools/call", {"name": "genie_list_views", "arguments": {"view": "sales_invoices"}})
        self.assertEqual(one_resp.status_code, 200)
        one_data = json.loads(one_resp.json()["result"]["content"][0]["text"])
        self.assertEqual(one_data["views"][0]["name"], "sales_invoices")
        self.assertIn("columns", one_data["views"][0])
        self.assertEqual(one_data["sample"]["rows_you_can_read"], 5)
        self.assertEqual(calls, [("plx.sql", {"describe": True}), ("plx.sql", {"describe": "sales_invoices"})])

    def test_package_tools_dispatch_through_reader_worker(self) -> None:
        backend = MockBackend()
        calls: list[tuple[str, dict]] = []

        class _FakeView:
            def _call(self, tool: str, arguments: dict) -> dict:
                calls.append((tool, dict(arguments)))
                return {"ok": True, "tool": tool, "args": dict(arguments)}

        class _FakeWorker:
            def run(self, reader, fn, *, timeout=None):
                return fn(_FakeView())

        backend.reads = _FakeWorker()  # type: ignore[attr-defined]
        app = create_app(
            backend,
            DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        assert client.post("/api/auth/dev-login", json={}).status_code == 200

        for name, arguments in (
            ("plx.purchase_order_package", {"po": "PO7712"}),
            ("plx.party_relationship_brief", {"overdue_customers": True}),
            ("plx.shipment_cost_package", {"carrier": "Summit"}),
            ("plx.pricing_catalog_brief", {"query": "shampoo"}),
        ):
            resp = _rpc(client, "tools/call", {"name": name, "arguments": arguments})
            self.assertEqual(resp.status_code, 200)
            res = resp.json()["result"]
            self.assertFalse(res["isError"])
            parsed = json.loads(res["content"][0]["text"])
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["tool"], name)
        self.assertEqual(len(calls), 4)

    def test_unexpected_tool_exceptions_are_sanitized_and_logged(self) -> None:
        from operator_api.errors import UserFacing

        backend = MockBackend()
        secret_msg = "FATAL: password authentication failed for postgresql://plx:s3cr3t@10.0.0.5/prod"

        class _ExplodingWorker:
            def __init__(self, exc: Exception) -> None:
                self._exc = exc

            def run(self, reader, fn, *, timeout=None):
                raise self._exc

        backend.reads = _ExplodingWorker(RuntimeError(secret_msg))  # type: ignore[attr-defined]
        app = create_app(
            backend,
            DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        assert client.post("/api/auth/dev-login", json={}).status_code == 200

        for tool_name, arguments in (
            ("genie_list_views", {}),
            ("genie_sql", {"sql": "SELECT 1"}),
            ("plx.purchase_order_package", {"po": "PO7712"}),
        ):
            with self.assertLogs("operator_api.genie_mcp", "WARNING") as logs:
                resp = _rpc(client, "tools/call", {"name": tool_name, "arguments": arguments})
            self.assertEqual(resp.status_code, 200)
            result = resp.json()["result"]
            self.assertTrue(result["isError"])
            payload = json.loads(result["content"][0]["text"])
            self.assertEqual(payload, {"error": "Tool execution failed.", "code": "internal"})
            self.assertNotIn("s3cr3t", result["content"][0]["text"])
            self.assertNotIn("postgresql://", result["content"][0]["text"])
            self.assertIn(secret_msg, " ".join(logs.output))

        # Explicit parameter validation and UserFacing errors stay structured and safe
        bad_param = _rpc(client, "tools/call", {"name": "genie_sql", "arguments": {"measure": "revenue"}})
        self.assertEqual(bad_param.status_code, 200)
        bad_payload = json.loads(bad_param.json()["result"]["content"][0]["text"])
        self.assertEqual(bad_payload["code"], "invalid_params")

        backend.reads = _ExplodingWorker(UserFacing("view_denied", "You cannot open that view.", 403))  # type: ignore[attr-defined]
        uf_resp = _rpc(client, "tools/call", {"name": "genie_list_views", "arguments": {}})
        self.assertEqual(uf_resp.status_code, 200)
        uf_payload = json.loads(uf_resp.json()["result"]["content"][0]["text"])
        self.assertEqual(uf_payload, {"error": "You cannot open that view.", "code": "view_denied"})


if __name__ == "__main__":
    unittest.main()
