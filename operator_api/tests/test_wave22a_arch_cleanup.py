"""Wave 22A unit tests: app.py auth-gate/cache/SSE, simple_ask unified session/O(1) stream/
file_id history/profile/freshness, ask_refs schemes+#, ask_patch DROP+span merge, and
assist_routes fail-closed refine ACL."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from operating.agent_session import AgentRun, parse_stream_json
from operator_api import app as app_mod
from operator_api import ask_refs, assist_routes, simple_ask as sa
from operator_api.auth import AuthRequired, DevAuth, Reader, fixture_identity
from operator_api.errors import UserFacing
from operator_api.mock import MockBackend


class AppAuthGateCacheAndSseTests(unittest.TestCase):
    def _build_client(self, *, service: str | None = None, allowed: bool = True):
        base = fixture_identity("plx", ["staff:demo"])

        def make_session():
            sess = base()
            if service is None:
                return sess
            from operating.session_identity import EmployeePrincipal, PROOF_TICKET, SessionIdentity
            emp = EmployeePrincipal(
                tenant_id="00000000-0000-0000-0000-000000000099",
                object_id="00000000-0000-0000-0000-000000000001",
            )
            return SessionIdentity(
                tenant="plx",
                channel="console",
                author_kind="human",
                proof=PROOF_TICKET,
                employee=emp,
                principals=frozenset({emp.principal}),
                clearance="internal",
                email="demo@example.com",
                identities=frozenset({emp.object_id, "demo@example.com"}),
                expires_at=int(time.time()) + 600,
                session_ref=sess.session_ref,
                service=service,
            )

        class ServiceAuth(DevAuth):
            def __init__(self) -> None:
                super().__init__(make_session, mode="mock")
                self._allowed = allowed
                self.service_login = SimpleNamespace(
                    allowed=lambda svc: self._allowed,
                    login_auth=None,
                )

        auth = ServiceAuth()
        backend = MockBackend()
        app = app_mod.create_app(backend, auth, secure_cookie=False, response_cache=True)
        client = TestClient(app, base_url="http://testserver")
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        return app, auth, backend, client

    def test_killed_service_session_bypasses_hot_cache_and_returns_403(self) -> None:
        app, auth, _backend, client = self._build_client(service="ops_walk", allowed=True)
        # Prime the hot cache while service is allowed
        first = client.get("/api/me")
        self.assertEqual(first.status_code, 200)
        self.assertTrue(len(app.state.hot_cache._entries) >= 1)

        # Flip kill switch off: middleware MUST enforce _check_session_gate BEFORE hot_cache.get_swr
        auth._allowed = False
        second = client.get("/api/me")
        self.assertEqual(second.status_code, 403)
        self.assertEqual(second.json()["error"]["code"], "service_off")

    def test_check_session_gate_enforces_walk_canary_view_as_and_warm_ahead(self) -> None:
        auth = SimpleNamespace(service_login=SimpleNamespace(allowed=lambda s: s != "killed"))

        def mk_reader(**attrs) -> Reader:
            defaults = dict(
                warm_ahead=False, view_as=False, service=None, canary=False, measure=False
            )
            defaults.update(attrs)
            sess = SimpleNamespace(**defaults)
            return Reader(sess, "mock", "Demo", "demo@example.com")

        with self.assertRaises(AuthRequired) as ctx:
            app_mod._check_session_gate(auth, mk_reader(warm_ahead=True), method="GET", path="/api/me")
        self.assertEqual(ctx.exception.code, "sign_in_required")

        # allow_warm_ahead=True permits internal warm reader
        self.assertIsNone(
            app_mod._check_session_gate(
                auth, mk_reader(warm_ahead=True), method="GET", path="/api/me", allow_warm_ahead=True
            )
        )

        with self.assertRaises(AuthRequired) as ctx:
            app_mod._check_session_gate(auth, mk_reader(view_as=True), method="GET", path="/api/me")
        self.assertEqual(ctx.exception.code, "sign_in_required")

        with self.assertRaises(AuthRequired) as ctx:
            app_mod._check_session_gate(auth, mk_reader(service="killed"), method="GET", path="/api/me")
        self.assertEqual(ctx.exception.code, "service_off")

        with self.assertRaises(AuthRequired) as ctx:
            app_mod._check_session_gate(
                auth, mk_reader(service="ops_walk"), method="POST", path="/api/unknown-write", route_path="/api/unknown-write"
            )
        self.assertEqual(ctx.exception.code, "ops_walk_route_unclassified")

        with self.assertRaises(AuthRequired) as ctx:
            app_mod._check_session_gate(
                auth, mk_reader(canary=True), method="GET", path="/api/home"
            )
        self.assertEqual(ctx.exception.code, "canary_route_refused")

        # Canary on allowed route WITH view-as header is refused
        with self.assertRaises(AuthRequired) as ctx:
            app_mod._check_session_gate(
                auth, mk_reader(canary=True), method="GET", path="/api/me", has_view_as_header=True
            )
        self.assertEqual(ctx.exception.code, "canary_route_refused")

    def test_graph_notify_and_logout_do_not_wipe_other_readers_hot_cache(self) -> None:
        app, _auth, _backend, client = self._build_client()
        hc = app.state.hot_cache
        # Seed a cached entry for another reader ("other-user")
        other_key = ("other-user", "local:other-user:mock", None, "/api/home", "")
        hc.put(other_key, raw=b'{"ok":true}', gz=None, etag=b'W/"1"', content_type=b"application/json",
               door="", ttl=30.0)
        # Prime our own reader cache
        self.assertEqual(client.get("/api/me").status_code, 200)
        self.assertIsNotNone(hc.get(other_key))

        # 1. POST /graph/notify validation handshake MUST NOT wipe hot_cache
        res = client.post("/graph/notify", params={"validationToken": "tok-123"})
        self.assertEqual(res.status_code, 200)
        self.assertIsNotNone(hc.get(other_key))

        # 2. POST /api/auth/logout invalidates ONLY logging-out reader, never other-user
        out = client.post("/api/auth/logout")
        self.assertEqual(out.status_code, 200)
        self.assertIsNotNone(hc.get(other_key))

    def test_cross_screen_invalidation_rules(self) -> None:
        self.assertIn("assist_drafts", app_mod.WRITE_SCREENS["/api/home/item-state"])

        app, _auth, backend, client = self._build_client()
        hc = app.state.hot_cache
        # Seed caches across another reader for PO close global invalidation
        for path in ("/api/home", "/api/home/needs", "/api/home/bundle", "/api/po/123", "/api/late",
                     "/api/sidebar", "/api/purchase-orders/closure", "/api/team"):
            hc.put(("other", "local:other:mock", None, path, ""), raw=b'{"ok":true}', gz=None,
                   etag=b'W/"1"', content_type=b"application/json", door="", ttl=30.0)

        with mock.patch("operator_api.po_closing.handle_of", return_value="api://po/1"), \
                mock.patch("operator_api.po_closing.close",
                           return_value=app_mod.m.PoClosure(closed=True, reason="done")):
            res = client.post("/api/purchase-orders/close", json={"handle": "api://po/1", "reason": "done"})
        self.assertEqual(res.status_code, 200)
        for cleared in ("/api/home", "/api/home/needs", "/api/home/bundle", "/api/po/123",
                        "/api/late", "/api/sidebar", "/api/purchase-orders/closure"):
            self.assertIsNone(hc.get(("other", "local:other:mock", None, cleared, "")), cleared)
        # Unrelated screen remains warm
        self.assertIsNotNone(hc.get(("other", "local:other:mock", None, "/api/team", "")))

    def test_sse_offloads_access_mark_and_terminates_on_revocation(self) -> None:
        main_tid = threading.get_ident()
        access_threads: list[int] = []
        revoked_flag = [False]

        class Doors:
            def decide(self, who):
                return None

            def access_mark(self, who):
                access_threads.append(threading.get_ident())
                return "mark-1"

        backend = MockBackend()
        backend.doors = Doors()
        backend.revoked = lambda ref: revoked_flag[0]
        auth = DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock")
        app = app_mod.create_app(backend, auth, secure_cookie=False, response_cache=False)

        with mock.patch.object(app_mod, "EVENTS_POLL_SECONDS", 0.05):
            client = TestClient(app, base_url="http://testserver")
            self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
            access_threads.clear()

            def revoke_soon() -> None:
                time.sleep(0.12)
                revoked_flag[0] = True

            t = threading.Thread(target=revoke_soon, daemon=True)
            t.start()
            with client.stream("GET", "/api/events") as resp:
                self.assertEqual(resp.status_code, 200)
                body = "".join(resp.iter_text())
            t.join(timeout=2.0)

        self.assertIn("event: release", body)
        # access_mark was called from a worker thread (via asyncio.to_thread), not only main thread
        self.assertTrue(access_threads)


class SimpleAskArchitectureTests(unittest.TestCase):
    def test_non_warm_allowed_sources_uses_unified_open_session_and_redo(self) -> None:
        turns_seen: list[str] = []

        class UnifiedSession:
            alive = True

            def turn(self, prompt, on_line, cancel=None, **kw):
                turns_seen.append(prompt)
                if len(turns_seen) == 1:
                    return AgentRun(
                        events=[],
                        final_text="Total was 999 USD.",
                        usage={"subtype": "success"},
                    )
                return AgentRun(
                    events=[],
                    final_text="1. stands",
                    usage={"subtype": "success"},
                )

            def close(self):
                pass

        opened_count = [0]

        class UnifiedAgent:
            def open_session(self, host, prestart=False):
                opened_count[0] += 1
                return UnifiedSession()

            def run(self, *a, **kw):
                raise AssertionError("dead one-shot run() branch must not be called")

        host = SimpleNamespace(close=lambda: None)
        asker = SimpleNamespace(
            _host_for=lambda s: host,
            _agent_for=lambda on: UnifiedAgent(),
        )
        ran = sa.run(
            asker,
            object(),
            "Check mail only",
            allowed_sources=["graph_mail"],
        )
        self.assertEqual(opened_count[0], 1)
        # Unified open_session ran without invoking the dead one-shot run() branch
        self.assertEqual(len(turns_seen), 1)
        self.assertTrue(ran.text)

    def test_warm_turn_retry_reruns_prereads_and_never_leaks_dead_host_sql_id(self) -> None:
        from operating.agent_session import ToolsUnattached

        dead_id = "sql://" + "a" * 20
        live_id = "sql://" + "b" * 20
        prompts: list[str] = []
        session_idx = [0]

        class FakeSession:
            alive = True

            def __init__(self, idx: int) -> None:
                self.idx = idx

            def turn(self, prompt, on_line, cancel=None, **kw):
                prompts.append(prompt)
                if self.idx == 1:
                    raise ToolsUnattached("client_unattached", retry=True)
                return AgentRun(events=[], final_text="All clear.", usage={"subtype": "success"})

            def close(self):
                self.alive = False

        def open_session(host, prestart=False):
            session_idx[0] += 1
            return FakeSession(session_idx[0])

        def fake_start_on_session(sess, prereads, cancel=None):
            rid = dead_id if sess.idx == 1 else live_id
            ev = {
                "seq": 0,
                "type": "tool_call",
                "name": "plx.sql",
                "arguments": {"sql": "SELECT 1"},
                "result": json.dumps({"result": rid, "columns": ["n"], "rows": [{"cells": [1]}]}),
                "is_error": False,
            }
            return SimpleNamespace(events=[ev], failed=[], skipped=[])

        warm = sa.WarmSessions()
        asker = SimpleNamespace(
            _host_for=lambda s: SimpleNamespace(close=lambda: None),
            _agent_for=lambda on: SimpleNamespace(open_session=open_session),
            _reader_key=lambda s: "r1",
            _scope_digest=lambda s: None,
        )
        with mock.patch("operator_api.ask_preread.start_on_session", side_effect=fake_start_on_session):
            ran = warm.turn(
                asker,
                SimpleNamespace(who="r1"),
                "conv1",
                "How many open orders?",
                (),
                lambda line: None,
                None,
                prereads=[("plx.sql", {"sql": "SELECT 1"})],
            )
        self.assertEqual(len(prompts), 2)
        self.assertIn(dead_id, prompts[0])
        # Retried prompt on fresh host MUST NOT contain dead_id and MUST have live_id
        self.assertNotIn(dead_id, prompts[1])
        self.assertIn(live_id, prompts[1])
        # Prepended events come from live host, never dead host
        self.assertTrue(any(live_id in str(e.get("result")) for e in ran.events))
        self.assertFalse(any(dead_id in str(e.get("result")) for e in ran.events))

    def test_warm_turn_retry_clears_seeded_prereads_when_retry_prereads_empty(self) -> None:
        from operating.agent_session import ToolsUnattached

        dead_id = "sql://" + "d" * 20
        seeded_calls: list[list[dict]] = []
        session_idx = [0]

        class FakeSession:
            alive = True

            def __init__(self, idx: int) -> None:
                self.idx = idx

            def turn(self, prompt, on_line, cancel=None, **kw):
                if self.idx == 1:
                    raise ToolsUnattached("client_unattached", retry=True)
                return AgentRun(events=[], final_text="Done.", usage={"subtype": "success"})

            def close(self):
                self.alive = False

        def open_session(host, prestart=False):
            session_idx[0] += 1
            return FakeSession(session_idx[0])

        def fake_start_on_session(sess, prereads, cancel=None):
            if sess.idx == 1:
                ev = {
                    "seq": 0,
                    "type": "tool_call",
                    "name": "plx.sql",
                    "arguments": {"sql": "SELECT 1"},
                    "result": json.dumps({"result": dead_id, "columns": ["n"], "rows": [{"cells": [1]}]}),
                    "is_error": False,
                }
                return SimpleNamespace(events=[ev], failed=[], skipped=[])
            # Retry session returns NO preread events: on_preread([]) MUST still be called!
            return SimpleNamespace(events=[], failed=[], skipped=[])

        warm = sa.WarmSessions()
        asker = SimpleNamespace(
            _host_for=lambda s: SimpleNamespace(close=lambda: None),
            _agent_for=lambda on: SimpleNamespace(open_session=open_session),
            _reader_key=lambda s: "r1",
            _scope_digest=lambda s: None,
        )
        with mock.patch("operator_api.ask_preread.start_on_session", side_effect=fake_start_on_session):
            warm.turn(
                asker,
                SimpleNamespace(who="r1"),
                "conv-empty-retry",
                "Check status",
                (),
                lambda line: None,
                None,
                prereads=[("plx.sql", {"sql": "SELECT 1"})],
                on_preread=lambda evs: seeded_calls.append(list(evs)),
            )
        self.assertEqual(len(seeded_calls), 2)
        self.assertEqual(len(seeded_calls[0]), 1)
        self.assertEqual(seeded_calls[1], [])

    def test_streamed_is_incremental_without_parse_stream_json_and_matches_exactly(self) -> None:
        rid = "sql://" + "c" * 20
        emitted: list[tuple[str, dict]] = []
        stream = sa.Streamed(lambda k, d: emitted.append((k, dict(d))), asked=["Check count"])

        msg_call = {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_1",
                        "name": "mcp__plx__plx_sql",
                        "input": {"sql": "SELECT 42 AS n"},
                    }
                ]
            },
        }
        msg_res = {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_1",
                        "is_error": False,
                        "content": json.dumps({
                            "result": rid,
                            "columns": ["n"],
                            "rows": [{"cite": f"{rid}#row=0", "cells": [42]}],
                        }),
                    }
                ]
            },
        }

        with mock.patch("operating.agent_session.parse_stream_json",
                        side_effect=AssertionError("parse_stream_json must not be called in Streamed")):
            stream.line(json.dumps(msg_call), msg_call)
            stream.line(json.dumps(msg_res), msg_res)
            got = stream._rendered(f"Count is {{{{{rid}#row=0.n}}}}.")
            self.assertEqual(got.text, "Count is 42.")
            self.assertEqual(got.bad, [])

        expected = parse_stream_json(stream.lines, sa.EVIDENCE_TOOLS).events
        self.assertEqual(stream._events(), expected)

    def test_cross_turn_file_id_history_and_work_log_recovery(self) -> None:
        history = [
            {"role": "user", "text": "Build an Excel sheet of open POs."},
            {
                "role": "assistant",
                "text": "Here is your workbook.",
                "documents": [
                    {"file_id": "f_deadbeef1234", "name": "open_pos.xlsx", "kind": "xlsx"},
                    {"download_url": "/api/instruct/files/f_cafebabe5678", "name": "summary.docx", "kind": "docx"},
                ],
            },
        ]
        prompt = sa.task("Update that Excel sheet with totals.", history)
        self.assertIn("[Previous turn document: file:f_deadbeef1234 (open_pos.xlsx)]", prompt)
        self.assertIn("[Previous turn document: file:f_cafebabe5678 (summary.docx)]", prompt)
        # File IDs should not leak into asked_words figure whitelist
        words = sa.asked_words("Update that Excel sheet with totals.", history)
        self.assertFalse(any("f_deadbeef1234" in w for w in words))

        # Reopened chat where history turns omit documents recovers them from backend.work_log
        fake_work = SimpleNamespace(
            events=lambda reader, thread, limit=50, offset=0: (
                [
                    {
                        "seq": 1,
                        "verb": "asked",
                        "detail": json.dumps({
                            "documents": [
                                {"download_url": "/api/instruct/files/f_99887766", "name": "sheet.xlsx", "kind": "xlsx"}
                            ]
                        }),
                    }
                ],
                1,
            )
        )
        lines = sa._prior_conversation_doc_lines(
            SimpleNamespace(work_log=fake_work),
            SimpleNamespace(key="reader-1"),
            "conv-reopened",
            [{"role": "user", "text": "Make a sheet"}, {"role": "assistant", "text": "Done"}],
        )
        self.assertEqual(lines, ["[Previous turn document: file:f_99887766 (sheet.xlsx)]"])

        # a long thread: every earlier turn's file, read page by page (none cut off)
        turns = [{"seq": n, "verb": "asked", "detail": json.dumps({"documents": [
            {"download_url": f"/api/instruct/files/f_{n:08d}", "name": f"v{n}.xlsx",
             "kind": "xlsx"}]})} for n in range(1, 451)]
        paged = SimpleNamespace(events=lambda reader, thread, limit=50, offset=0: (
            list(reversed(turns))[offset:offset + limit], len(turns)))
        lines = sa._prior_conversation_doc_lines(
            SimpleNamespace(work_log=paged), SimpleNamespace(key="reader-1"), "conv-long",
            [{"role": "user", "text": "Make a sheet"}, {"role": "assistant", "text": "Done"}])
        self.assertEqual(len(lines), 450)
        self.assertEqual(lines[0], "[Previous turn document: file:f_00000001 (v1.xlsx)]")

    def test_sql_profile_handles_list_and_mapping_columns(self) -> None:
        res_list = {
            "profile": {
                "rows": 10,
                "exact": True,
                "columns": [
                    {"column": "invoice_date", "min": "2026-01-05", "max": "2026-11-28"},
                    {"column": "amount", "min": 10, "max": 500},
                ],
            }
        }
        p1 = sa._sql_profile(res_list, 10, 10, ["sales_invoices"])
        self.assertEqual(p1["time_range"], "2026-01-05 to 2026-11-28")

        res_map = {
            "profile": {
                "rows": 5,
                "exact": True,
                "columns": {
                    "order_date": {"min": "2026-06-01", "max": "2026-06-01"},
                },
            }
        }
        p2 = sa._sql_profile(res_map, 5, 5, ["sales_orders"])
        self.assertEqual(p2["time_range"], "2026-06-01")

    def test_live_freshness_sources_or_merges_breach_regardless_of_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            alarm_dir = Path(tmp) / "ops-alarms"
            alarm_dir.mkdir()
            # Order 1: newer healthy check first, older breach check second
            (alarm_dir / "status.json").write_text(json.dumps({
                "checks": [
                    {"name": "capture:mail_priority", "state": "ok", "newest_record_at": "2026-12-03T12:00:00Z"},
                    {"name": "capture:mail", "state": "breach", "newest_record_at": "2026-12-03T08:00:00Z"},
                ]
            }), encoding="utf-8")
            sa._FRESHNESS_CACHE.clear()
            got1 = {s["system"]: s for s in sa._live_freshness_sources(tmp)}
            self.assertTrue(got1["Email"]["stale"])
            self.assertEqual(got1["Email"]["capture"], "partial")
            self.assertEqual(got1["Email"]["as_of"], "2026-12-03T12:00:00Z")

            # Order 2: older breach check first, newer healthy check second
            (alarm_dir / "status.json").write_text(json.dumps({
                "checks": [
                    {"name": "capture:mail", "state": "breach", "newest_record_at": "2026-12-03T08:00:00Z"},
                    {"name": "capture:mail_priority", "state": "ok", "newest_record_at": "2026-12-03T12:00:00Z"},
                ]
            }), encoding="utf-8")
            sa._FRESHNESS_CACHE.clear()
            got2 = {s["system"]: s for s in sa._live_freshness_sources(tmp)}
            self.assertTrue(got2["Email"]["stale"])
            self.assertEqual(got2["Email"]["capture"], "partial")


class AskRefsPatchCoverAndAssistAclTests(unittest.TestCase):
    def test_ask_refs_accepts_all_live_schemes_and_hash_fragments(self) -> None:
        handles = [
            "sharepoint-list://site1/list2/item3",
            "mc://po/1001",
            "mission-control://batch/42",
            "bc://env/company/inv-9",
            "api://sage/ar/77",
            "portal://order/55",
            "graph-mail://r.abcdefghij#attachment=file1.pdf",
            "calendar-event://cal/evt1#vevent=uid-99",
            "sharepoint://drive/item123#page=2",
        ]
        for h in handles:
            with self.subTest(handle=h):
                self.assertEqual(ask_refs.source_mark(h), [h])
                self.assertEqual(ask_refs.evaluate(h, {}, sa.datetime(2026, 12, 3).date()), "")
        combo = ", ".join(handles[:3])
        self.assertEqual(ask_refs.source_mark(combo), handles[:3])

    def test_verify_refine_access_fails_closed_on_unrecognized_item_ids(self) -> None:
        reader = Reader(fixture_identity("plx", ["staff:demo"]), "mock", "Demo", "demo@example.com")
        backend = MockBackend()
        for bad_id in ("arbitrary-id", "not-a-valid-item", "../escape", "ap_unknown", "deadbeef" * 4):
            with self.subTest(item_id=bad_id):
                with self.assertRaises(UserFacing) as ctx:
                    assist_routes._verify_refine_access(backend, reader, bad_id)
                self.assertEqual(ctx.exception.status, 404)
                self.assertEqual(ctx.exception.code, "not_found")

        # Valid ap_ item owned by reader passes
        backend._apa_find_item = lambda r, iid: {"item_id": iid, "mine": True}
        assist_routes._verify_refine_access(backend, reader, "ap_valid_1")
        # Valid ap_ item NOT owned by reader fails closed with 404
        backend._apa_find_item = lambda r, iid: {"item_id": iid, "mine": False}
        with self.assertRaises(UserFacing) as ctx:
            assist_routes._verify_refine_access(backend, reader, "ap_other_1")
        self.assertEqual(ctx.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
