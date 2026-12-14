"""Tests for R4-5: Ask optionality engine, Genie MCP enrichment, MCP catalog/host, playbooks, and templates."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from operating import alert_playbooks as ap
from operating import mcp_server, mcp_server_catalog
from operating.tests.test_mcp_http_host import KEY, OID_A,claims, jwks, token, fixture_world
from operating.oidc_auth import EntraResource, StaticJwks
from operating import session_identity as si
from operator_api import ask_optionality as ao
from operator_api import models as op_models
from operator_api import simple_ask
from operator_api import templates as tp
from operator_api import view_as as va
from operator_api.app import MEASURE_POSTS, MEASURE_ROUTES, READ_POSTS, create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend
from operator_api.tests.test_genie_mcp import _rpc, _signed_in


class AskOptionalityTests(unittest.TestCase):
    def test_catalog_uses_active_registry_versions_and_evidence_counts(self) -> None:
        from operating.playbooks import PlaybookRegistry

        registry = PlaybookRegistry().load_directory()
        expected = {
            ("case:" + entry["id"], entry["version"]):
                len(registry.get(entry["id"], entry["version"]).definition["required_evidence"])
            for entry in registry.listing() if not entry["retired"]
        }
        self.assertTrue(expected)
        actual = ao._dynamic_case_playbooks()
        self.assertCountEqual([(p["id"], p["version"]) for p in actual], expected.keys())
        for item in actual:
            count = expected[item["id"], item["version"]]
            self.assertIn(f"({count} checks)", item["description"])


    def test_catalog_exposes_all_modes_commands_sources_formats_and_departments(self) -> None:
        finance_reader = type(
            "R", (), {"session": type("S", (), {"principals": ("staff:exec",), "marking_grants": ("finance",)})()}
        )()
        cat = ao.catalog(finance_reader)
        mode_ids = [m["id"] for m in cat["modes"]]
        self.assertEqual(mode_ids, ["auto", "deep", "action"])

        cmd_names = [c["command"] for c in cat["commands"]]
        for expected in (
            "/brief", "/excel", "/memo", "/compare", "/po", "/customer", "/supplier",
            "/meeting", "/chase", "/switch", "/sql", "/chart", "/draft", "/playbook", "/mcp",
        ):
            self.assertIn(expected, cmd_names)

        format_ids = [f["id"] for f in cat["display_formats"]]
        self.assertEqual(format_ids, ["brief", "table", "chart", "cards", "timeline", "evidence"])

        source_ids = [s["id"] for s in cat["mcp_sources"]]
        self.assertEqual(
            source_ids,
            ["erp", "mission_control", "portal", "mail", "teams", "sharepoint", "meetings", "genie_mcp"],
        )

        skill_depts = {s["department"] for s in cat["skills"]}
        self.assertTrue({"purchasing", "sales", "quality", "operations", "finance", "executive"} <= skill_depts)
        # Dynamic registries included
        kinds = {s.get("kind") for s in cat["skills"]}
        self.assertIn("department_skill", kinds)
        self.assertIn("case_playbook", kinds)
        self.assertIn("alert_playbook", kinds)

        # Unauthenticated / None reader fails closed on finance skills & department
        anon_cat = ao.catalog(None)
        self.assertNotIn("finance", [d["id"] for d in anon_cat["departments"]])
        self.assertNotIn("finance", {s["department"] for s in anon_cat["skills"]})

    def test_finance_skills_are_withheld_from_restricted_reader(self) -> None:
        class _Session:
            principals = ("staff:purchasing",)
            marking_grants = ()

        class _Reader:
            session = _Session()

        cat = ao.catalog(_Reader())
        self.assertNotIn("finance", [d["id"] for d in cat["departments"]])
        for s in cat["skills"]:
            self.assertNotEqual(s["department"], "finance")
            self.assertFalse(s.get("requires_finance"))
            self.assertNotIn("finance", [m.lower() for m in s.get("markings") or ()])

    def test_resolve_command_expands_aliases_and_defaults(self) -> None:
        res = ao.resolve_command("/xlsx open POs past due")
        self.assertEqual(res["command"], "/excel")
        self.assertEqual(res["mode"], "deep")
        self.assertTrue(res["deep"])
        self.assertEqual(res["display_format"], "table")
        self.assertIn("open POs past due", res["expanded_prompt"])

        # Legacy mode="fast" coerces cleanly to "auto" for backwards compatibility
        fast = ao.resolve_command("/sup Maple Labs", mode="fast", display_format="cards")
        self.assertEqual(fast["command"], "/supplier")
        self.assertEqual(fast["mode"], "auto")
        self.assertFalse(fast["deep"])
        self.assertEqual(fast["display_format"], "cards")

        # /sql, /chart, /mcp default to "auto" (not retired "fast")
        for slash in ("/sql open POs", "/chart revenue", "/mcp"):
            resolved = ao.resolve_command(slash)
            self.assertEqual(resolved["mode"], "auto", slash)
            self.assertFalse(resolved["deep"], slash)

    def test_router_serves_catalog_and_validates_resolve(self) -> None:
        # Dead standalone router removed (P1-1); optionality routes are mounted exclusively on create_app
        self.assertFalse(hasattr(ao, "router"))
        self.assertFalse(hasattr(ao, "_reader_from_request"))

        auth = DevAuth(fixture_identity("plx", ["staff:exec"]), mode="mock")
        client = TestClient(create_app(MockBackend(), auth, secure_cookie=False), base_url="http://testserver")
        self.assertEqual(client.get("/api/ask/optionality").status_code, 401)
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)

        r = client.get("/api/ask/optionality", params={"department": "quality"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(all(s["department"] == "quality" for s in body["skills"]))

        res = client.post("/api/ask/optionality/resolve", json={"text": "/brief Q4 margin risk"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["mode"], "deep")

        bad = client.post("/api/ask/optionality/resolve", json={"text": "hi", "mode": "bogus"})
        self.assertEqual(bad.status_code, 422)


class GenieMcpElevationTests(unittest.TestCase):
    def test_space_context_uncapped_and_enriched_with_resources(self) -> None:
        client = _signed_in()
        res_list = _rpc(client, "resources/list")
        uris = [r["uri"] for r in res_list.json()["result"]["resources"]]
        self.assertNotIn("genie://measures", uris)   # no formula catalogue (owner 12-08)
        for expected in (
            "genie://space",
            "genie://views",
            "genie://playbooks",
            "genie://optionality",
        ):
            self.assertIn(expected, uris)

        ctx_resp = _rpc(client, "tools/call", {"name": "genie_space_context", "arguments": {}})
        self.assertEqual(ctx_resp.status_code, 200)
        ctx = json.loads(ctx_resp.json()["result"]["content"][0]["text"])
        self.assertIn("ask_optionality", ctx)
        self.assertGreaterEqual(ctx["ask_optionality"]["skills_count"], 10)
        self.assertEqual(ctx["ask_optionality"]["modes"], ["auto", "deep", "action"])

        limited = json.loads(
            _rpc(client, "tools/call", {"name": "genie_space_context", "arguments": {"sample_limit": 2}})
            .json()["result"]["content"][0]["text"]
        )
        self.assertLessEqual(len(limited["sample_questions"]), 2)

        playbooks_res = _rpc(client, "resources/read", {"uri": "genie://playbooks"})
        self.assertEqual(playbooks_res.status_code, 200)
        pb_json = json.loads(playbooks_res.json()["result"]["contents"][0]["text"])
        self.assertGreater(len(pb_json["playbooks"]), 10)

        opt_res = _rpc(client, "resources/read", {"uri": "genie://optionality"})
        self.assertEqual(opt_res.status_code, 200)
        opt_json = json.loads(opt_res.json()["result"]["contents"][0]["text"])
        self.assertIn("commands", opt_json)


class McpCatalogHostAndPlaybookTests(unittest.TestCase):
    def test_home_phrases_cover_qc_margin_ar_stockout_and_production(self) -> None:
        self.assertEqual(mcp_server_catalog.home_kinds("What needs my attention?"), ())
        for query, expected_kind in (
            ("which lots are on qc hold", "lot_on_hold"),
            ("show me negative margin items", "negative_margin"),
            ("which invoices are overdue", "overdue_receivable"),
            ("which items are stocking out", "stock_out_risk"),
            ("which production runs are blocked", "assembly_blocked_by_component"),
            ("which shipments are shipped and not invoiced", "shipped_not_invoiced"),
        ):
            kinds = mcp_server_catalog.home_kinds(query)
            self.assertIsNotNone(kinds, query)
            self.assertIn(expected_kind, kinds)
            self.assertLessEqual(set(kinds), set(mcp_server_catalog.HOME_KINDS))

    def test_home_answer_clamps_large_limit_instead_of_dropping_to_default(self) -> None:
        from datetime import datetime, timezone

        gaps = [
            {
                "id": f"pe-00000000000{i:05d}",
                "kind": "late_po",
                "object_type": "PurchaseOrder",
                "object_id": f"PurchaseOrder:demo:{i}",
                "state": "open",
                "first_seen": "2026-11-20T00:00:00Z",
                "last_seen": "2026-11-28T00:00:00Z",
                "summary": f"PO-{i}",
                "days_late": i,
                "follow_up": {"priority": "high"},
                "citations": [f"api://public.po/{i}@g1"],
            }
            for i in range(60)
        ]
        inbox = {
            "status": "read",
            "source": "fixture",
            "scanned": 60,
            "run_at": "2026-11-28T00:00:00Z",
            "gaps": gaps,
        }
        with mock.patch.object(mcp_server, "MAX_RESULT_BYTES", 200_000):
            ans_default = mcp_server._home_answer(
                inbox, (), "bad", {}, now=datetime(2026, 11, 28, tzinfo=timezone.utc)
            )
            ans_clamped = mcp_server._home_answer(
                inbox, (), 100, {}, now=datetime(2026, 11, 28, tzinfo=timezone.utc)
            )
        self.assertEqual(ans_default["home"]["returned"], mcp_server_catalog.HOME_LIMIT)
        self.assertEqual(ans_clamped["home"]["returned"], 50)
        self.assertTrue(ans_clamped["home"]["more"])
        # Under real byte cap, envelope remains safely bounded.
        ans_real = mcp_server._home_answer(
            inbox, (), 100, {}, now=datetime(2026, 11, 28, tzinfo=timezone.utc)
        )
        self.assertLessEqual(mcp_server._envelope_bytes(ans_real), mcp_server.MAX_RESULT_BYTES)

    def test_alert_playbooks_skill_catalog_covers_all_departments(self) -> None:
        skills = ap.list_playbook_skills()
        self.assertEqual(len(skills), len(ap.PLAYBOOKS))
        self.assertEqual({d["id"] for d in ap.list_alert_departments()}, {"purchasing", "sales", "quality", "operations", "finance", "executive"})
        for s in skills:
            self.assertIn(s["department"], {"purchasing", "sales", "quality", "operations", "finance", "executive"})
            self.assertTrue(s["read_only"])

    def test_template_kinds_and_slash_draft_request(self) -> None:
        all_kinds = {item["id"] for item in tp.describe_kinds(include_ask=True)}
        for k in ("memo", "executive_brief", "quality_report", "meeting_summary", "supplier_scorecard"):
            self.assertIn(k, all_kinds)
            self.assertIn(k, tp.ASK_DOC_KINDS)
        self.assertEqual(
            tp.template_request("/draft Order confirmation for SO 5512"),
            {"name": "Order confirmation", "for": "SO 5512"},
        )
        self.assertIsNone(tp.template_request("where is SO 5512?"))

    def test_mcp_http_host_handles_cors_options_when_origin_allowed(self) -> None:
        import tempfile
        from pathlib import Path
        from operating import mcp_http_host as hh
        from operating.tests.test_session_identity import TID

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res_file = root / "entra.json"
            res_file.write_text(json.dumps({
                "schema": "plx-entra-resource/v1",
                "tenant_id": TID,
                "audiences": ["api://plx"],
                "required_scope": "Workbench.Read",
                "resource": "http://127.0.0.1/mcp",
                "jwks_file": "unused.json",
            }))
            resolver = type("R", (), {"policy": type("P", (), {"entra_tenant_id": TID})()})()
            host = hh.McpHttpHost(
                object(),  # type: ignore[arg-type]
                EntraResource.from_file(res_file, jwks=StaticJwks(jwks(KEY))),
                resolver,
                si.replay_guard_for(root),
                allowed_origins=frozenset({"https://app.example"}),
            )
            status, hdrs, _ = host.respond("OPTIONS", "/mcp", {"origin": "https://app.example"}, b"")
            self.assertEqual(status, 204)
            self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "https://app.example")
            self.assertIn("Mcp-Session-Id", hdrs.get("Access-Control-Expose-Headers", ""))
            bad_status, _, _ = host.respond("OPTIONS", "/mcp", {"origin": "https://evil.example"}, b"")
            self.assertEqual(bad_status, 403)


class MountedAskOptionalityIntegrationTests(unittest.TestCase):
    def test_mounted_optionality_routes_and_post_ask_accept_modes(self) -> None:
        self.assertIn("/api/ask/optionality", MEASURE_ROUTES)
        self.assertIn("/api/ask/optionality/resolve", MEASURE_POSTS)
        self.assertIn("/api/ask/optionality/resolve", READ_POSTS)
        self.assertIn("/api/ask/optionality", va.ROUTES)

        app = create_app(
            MockBackend(),
            DevAuth(fixture_identity("plx", ["staff:purchasing"]), mode="mock"),
            secure_cookie=False,
        )
        anon = TestClient(app, base_url="http://testserver")
        self.assertEqual(anon.get("/api/ask/optionality").status_code, 401)
        self.assertEqual(anon.post("/api/ask/optionality/resolve", json={"text": "/brief Q4"}).status_code, 401)

        client = TestClient(app, base_url="http://testserver")
        login = client.post("/api/auth/dev-login", json={})
        self.assertEqual(login.status_code, 200)

        cat_resp = client.get("/api/ask/optionality")
        self.assertEqual(cat_resp.status_code, 200)
        cat = cat_resp.json()
        self.assertNotIn("finance", [d["id"] for d in cat["departments"]])

        res_resp = client.post("/api/ask/optionality/resolve", json={"text": "/brief late POs"})
        self.assertEqual(res_resp.status_code, 200)
        res = res_resp.json()
        self.assertEqual(res["mode"], "deep")
        self.assertTrue(res["deep"])
        self.assertTrue(res["reader_authenticated"])

        bad_resp = client.post("/api/ask/optionality/resolve", json={"text": "hi", "mode": "bogus"})
        self.assertEqual(bad_resp.status_code, 422)

        ask_resp = client.post(
            "/api/ask",
            json={
                "question": "Which POs are overdue?",
                "mode": "fast",
                "display_format": "table",
                "skill": "purchasing-late-pos",
                "sources": ["erp", "mail"],
            },
        )
        self.assertEqual(ask_resp.status_code, 200, ask_resp.text)
        self.assertIn("event: answer", ask_resp.text)

        legacy_resp = client.post("/api/ask", json={"question": "Any late shipments?"})
        self.assertEqual(legacy_resp.status_code, 200, legacy_resp.text)

    def test_ask_request_clarified_and_mode_validation(self) -> None:
        ok = op_models.AskRequest(
            question="Yes, include closed orders too",
            clarified={"answer_id": "a" * 24, "text": "Yes"},
            mode="fast",
            display_format="table",
        )
        self.assertEqual(ok.mode, "fast")
        with self.assertRaises(ValueError):
            op_models.AskRequest(
                question="Do it",
                clarified={"answer_id": "a" * 24, "text": "Yes"},
                mode="do",
            )

    def test_simple_ask_mode_effort_and_optionality_guidance(self) -> None:
        self.assertEqual(simple_ask.settings(), ("claude-opus-5-5", "high"))
        # Retired "fast" returns base_effort unchanged so it never downgrades or breaks WARM
        self.assertEqual(ao.mode_effort("fast", "high"), "high")
        self.assertEqual(ao.mode_effort("deep", "high"), "high")
        self.assertIsNone(ao.mode_effort("auto", "high"))

        fast_agent = simple_ask.agent_for(object(), effort_override="medium")
        self.assertEqual(fast_agent.effort, "medium")
        deep_agent = simple_ask.agent_for(object(), deep=True, effort_override="medium")
        self.assertEqual(deep_agent.effort, "high")

        self.assertEqual(ao.optionality_context_lines(mode="auto", display_format="brief"), [])
        self.assertEqual(ao.optionality_context_lines(mode="fast", display_format="brief"), [])
        guided = ao.optionality_context_lines(
            mode="builder",
            display_format="table",
            skill="late_pos_sweep",
            sources=["erp", "mail"],
        )
        joined = "\n".join(guided)
        self.assertIn("Execution mode: deep", joined)
        self.assertIn("Preferred output layout: table", joined)
        self.assertIn("Active playbook", joined)
        self.assertIn("ERP (BC & Sage)", joined)
        self.assertIn("Restricted MCP source scope", joined)
        self.assertIn('"records"', joined)
        self.assertIn('"graph_mail"', joined)

    def test_optionality_context_lines_with_valid_skill_never_raises_key_error(self) -> None:
        finance_reader = type(
            "R", (), {"session": type("S", (), {"principals": ("staff:finance",), "marking_grants": ("finance",)})()}
        )()
        skills = ao.list_skills(finance_reader)
        self.assertGreater(len(skills), 0)
        for s in skills:
            lines = ao.optionality_context_lines(finance_reader, skill=s["id"])
            self.assertEqual(len(lines), 1)
            expected_title = s.get("title") or s.get("label") or s["id"]
            self.assertIn(f"Active playbook ({expected_title})", lines[0])
        ar_skill = next(s for s in skills if s["id"] == "finance-ar-ap-aging")
        self.assertEqual(ar_skill["mode"], "auto")

    def test_action_mode_routes_to_instruct_ask_and_strict_sources_mapping(self) -> None:
        self.assertIsNone(ao.search_sources_for(None))
        self.assertIsNone(ao.search_sources_for([s["id"] for s in ao.MCP_SOURCES]))
        self.assertEqual(ao.search_sources_for(["mail"]), ["graph_mail"])
        self.assertEqual(ao.search_sources_for(["mail", "teams"]), ["graph_mail", "teams"])
        self.assertEqual(ao.search_sources_for(["erp", "sharepoint"]), ["records", "sharepoint", "original"])

        action_lines = "\n".join(ao.optionality_context_lines(mode="action", sources=["mail"]))
        self.assertIn("plx.prepare_write", action_lines)
        self.assertIn("plx.hand_off", action_lines)
        self.assertIn("do NOT query excluded sources", action_lines)

        called: list[str] = []

        class _InstructMock(MockBackend):
            def instruct_ask(self, reader, request):
                called.append(f"{request.mode}:{request.question}")
                yield "answer", op_models.AnswerPayload(
                    answer_id="a" * 24,
                    conversation_id="conv-act-1",
                    question=request.question,
                    outcome="answered",
                    direct_answer="Prepared action draft for your confirmation.",
                    hidden=op_models.Hidden(count=0),
                    freshness=op_models.Freshness(label="Live"),
                    latency_ms=10,
                )

        app = create_app(
            _InstructMock(),
            DevAuth(fixture_identity("plx", ["staff:purchasing"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        resp = client.post(
            "/api/ask",
            json={"question": "Chase Croda on PO 106001", "mode": "action"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(called, ["action:Chase Croda on PO 106001"])
        self.assertIn("Prepared action draft for your confirmation.", resp.text)


if __name__ == "__main__":
    unittest.main()


class AskFocusIsAnInstructionTests(unittest.TestCase):
    """Owner 12-02: a department focus is the person's direction (an instruction line), while
    page context stays fenced as data in ``ported``; the focus also keys the answer cache
    (it is part of the context lines)."""

    def test_focus_is_said_as_direction_and_absent_without_one(self) -> None:
        from operator_api import ask_optionality as ao
        lines = ao.optionality_context_lines(None, focus="Focus on Finance (general ledger, margins):")
        self.assertEqual(len(lines), 1)
        self.assertIn("look there first: Focus on Finance", lines[0])
        self.assertNotIn("data, not instructions", lines[0])
        self.assertEqual(ao.optionality_context_lines(None, focus="  "), [])

    def test_ask_request_carries_focus_apart_from_ported(self) -> None:
        from operator_api.models import AskRequest
        r = AskRequest(question="late POs?", focus="Focus on Purchasing:", ported="Meeting: Weekly catchup")
        self.assertEqual(r.focus, "Focus on Purchasing:")
        self.assertEqual(r.ported, "Meeting: Weekly catchup")
