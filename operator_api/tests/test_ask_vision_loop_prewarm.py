"""Tests for Pillar 2 Ask improvements:
1. ACL-gated multimodal image viewing in ``plx.read_document`` + ``serve_gate`` MCP image blocks
   (0-OCR photos, OCR+image, size/dimension caps, fail-closed ACL & people-exclusion, no base64 leak).
2. Non-blocking runaway read-loop guard (``ReadLoopGuard`` + ``serve_gate``) and tightened
   ``simple_ask.METHOD`` guidance.
3. ``AgentAsk.prewarm()`` and ``AgentAsk.agent_for()`` regression (no ``AttributeError``).

All people, files, and records here are synthetic; no network or external systems.
Evidence label: isolated-fixture."""
from __future__ import annotations

import base64
import io
import json
import logging
import os
from pathlib import Path
import random
import sys
import tempfile
import textwrap
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from integrations.people_exclusion import PeopleExclusion
from operating import agent_session as ags
from operating import doc_read
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api import agent_ask as aa
from operator_api import ask_refs
from operator_api import doc_read_tool as drt
from operator_api import simple_ask as sa
from operator_api.auth import Reader
from operator_api.mock import MockBackend

try:
    from PIL import Image, PngImagePlugin
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

OWNER = ("alex@example.test", "11111111-1111-4111-8111-111111111111")
OTHER = ("jordan@example.test", "22222222-2222-4222-8222-222222222222")
EXCLUDED = ("hidden@example.test", "99999999-9999-4999-8999-999999999999")
MAIL_ATT = "graph-mail://box-1/msg-1@v1#attachment=att-1&sha256=" + ("a" * 64)
SP_IMG = "sharepoint://b%21drive-1/01IMG@%22%7BE1%7D%2C1%22"


def _reader(who: tuple[str, str]) -> Reader:
    return Reader(
        session=fixture_session(
            "plx", [f"staff:{who[0].split('@')[0]}"],
            channel=CHANNEL_CONSOLE, subject_email=who[0], subject_oid=who[1],
        ),
        mode="mock", display_name=who[0], email=who[0],
    )


def _jpeg_bytes(width: int = 320, height: int = 240, *, color=(40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _png_bytes(width: int = 200, height: int = 150, *, rgba: bool = False,
               meta: dict[str, str] | None = None, noisy: bool = False) -> bytes:
    mode = "RGBA" if rgba else "RGB"
    img = Image.new(mode, (width, height), (20, 160, 90, 180) if rgba else (20, 160, 90))
    if noisy:
        rng = random.Random(42)
        raw = bytes(rng.getrandbits(8) for _ in range(width * height * (4 if rgba else 3)))
        img = Image.frombytes(mode, (width, height), raw)
    info = None
    if meta:
        info = PngImagePlugin.PngInfo()
        for k, v in meta.items():
            info.add_text(k, v)
    buf = io.BytesIO()
    img.save(buf, format="PNG", pnginfo=info)
    return buf.getvalue()


@unittest.skipUnless(HAS_PIL, "Pillow required for image generation tests")
class MultimodalImageViewingTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(drt.KEPT.items.clear)
        drt.KEPT.items.clear()
        self.b = MockBackend()
        self.guard = PeopleExclusion([EXCLUDED[1]])
        self.guard.attach_directory([
            (OWNER[1], OWNER[0], []),
            (OTHER[1], OTHER[0], []),
            (EXCLUDED[1], EXCLUDED[0], []),
        ])
        self.b.people_guard = lambda: self.guard
        self.b.instruct_uploads = None
        self.b.state_dir = Path(tmp.name)
        self.owner = _reader(OWNER)
        self.other = _reader(OTHER)

    def test_zero_ocr_photo_returns_image_block_for_mail_and_sharepoint(self):
        photo = _jpeg_bytes(640, 480)
        self.b.prepared_mail_attachment = lambda r, c: (
            ("bottle-photo.jpg", photo, None) if r.key == self.owner.key and c == MAIL_ATT else None
        )
        self.b.prepared_doc_read = lambda r, c: (
            ("packaging.jpg", photo, '"e1"') if r.key == self.owner.key and c == SP_IMG else None
        )
        with mock.patch.object(doc_read, "read", side_effect=doc_read.Unread("OCR found no words in it.")):
            for cite, expected_name in ((MAIL_ATT, "bottle-photo.jpg"), (SP_IMG, "packaging.jpg")):
                with self.subTest(citation=cite):
                    got = drt.call(self.b, self.owner, {"citation": cite})
                    self.assertNotIn("error", got, got)
                    self.assertEqual(got["kind"], "image")
                    self.assertEqual(got["name"], expected_name)
                    self.assertEqual(
                        got["note"],
                        "Image attached for visual inspection (no printed text detected by OCR)",
                    )
                    self.assertTrue(got["complete"])
                    self.assertFalse(got["truncated"])
                    blk = got.get("_image_block")
                    self.assertIsInstance(blk, dict)
                    self.assertEqual(blk["type"], "image")
                    self.assertEqual(blk["mimeType"], "image/jpeg")
                    raw = base64.b64decode(blk["data"], validate=True)
                    self.assertLessEqual(len(raw), drt.IMAGE_MAX_BYTES)

    def test_image_with_ocr_text_returns_both_ocr_and_image_block(self):
        photo = _jpeg_bytes(400, 300)
        self.b.prepared_mail_attachment = lambda r, c: (
            ("label.jpg", photo, None) if r.key == self.owner.key and c == MAIL_ATT else None
        )
        fake_reading = doc_read.Reading("image", "LOT 26001A 500mL", parts=1, ocr_pages=1, ocr_numbers=[1])
        with mock.patch.object(doc_read, "read", return_value=fake_reading):
            got = drt.call(self.b, self.owner, {"citation": MAIL_ATT})
        self.assertNotIn("error", got)
        self.assertIn("LOT 26001A 500mL", got["content"]["untrusted_text"])
        self.assertEqual(got["ocr_pages"], 1)
        self.assertIn("visual inspection", got["note"])
        self.assertEqual(got["_image_block"]["type"], "image")
        self.assertEqual(got["_image_block"]["mimeType"], "image/jpeg")

    def test_large_image_is_resized_and_size_capped_and_corrupt_bytes_fail_safely(self):
        # High-entropy 1800x1400 PNG well over 1 MB and over 1280px longest edge
        huge_png = _png_bytes(1800, 1400, noisy=True)
        self.assertGreater(len(huge_png), drt.IMAGE_MAX_BYTES)
        blk = drt._prepare_image_block(huge_png)
        self.assertIsNotNone(blk)
        assert blk is not None
        decoded = base64.b64decode(blk["data"], validate=True)
        self.assertLessEqual(len(decoded), drt.IMAGE_MAX_BYTES)
        with Image.open(io.BytesIO(decoded)) as out_img:
            self.assertLessEqual(max(out_img.size), drt.IMAGE_MAX_DIM)

        # Transparent PNG under cap stays PNG
        alpha_png = _png_bytes(160, 120, rgba=True)
        alpha_blk = drt._prepare_image_block(alpha_png)
        self.assertIsNotNone(alpha_blk)
        self.assertEqual(alpha_blk["mimeType"], "image/png")

        # Corrupt bytes with valid PNG magic never crash and return unreadable
        corrupt = b"\x89PNG\r\n\x1a\n" + b"not-real-png-data" * 10
        self.assertIsNone(drt._prepare_image_block(corrupt))
        self.b.prepared_mail_attachment = lambda r, c: (
            ("broken.png", corrupt, None) if r.key == self.owner.key and c == MAIL_ATT else None
        )
        with mock.patch.object(doc_read, "read", side_effect=doc_read.Unread("OCR found no words in it.")):
            got = drt.call(self.b, self.owner, {"citation": MAIL_ATT})
        self.assertEqual(got["error"]["code"], "unreadable")
        self.assertNotIn("_image_block", got)

    def test_acl_and_people_exclusion_fail_closed_for_images(self):
        photo = _jpeg_bytes(200, 200)
        self.b.prepared_mail_attachment = lambda r, c: (
            ("product.jpg", photo, None) if r.key == self.owner.key and c == MAIL_ATT else None
        )
        with mock.patch.object(doc_read, "read", side_effect=doc_read.Unread("OCR found no words in it.")):
            # 1. Another reader without ACL gets not_readable and no image block
            denied = drt.call(self.b, self.other, {"citation": MAIL_ATT})
            self.assertEqual(denied["error"]["code"], "not_readable")
            self.assertNotIn("_image_block", denied)

            # 2. Excluded person in filename (even glued to .jpg extension) -> egress_withheld
            self.b.prepared_mail_attachment = lambda r, c: (
                (f"photo_from_{EXCLUDED[0]}.jpg", photo, None)
                if r.key == self.owner.key and c == MAIL_ATT else None
            )
            by_name = drt.call(self.b, self.owner, {"citation": MAIL_ATT})
            self.assertEqual(by_name["error"]["code"], "egress_withheld")
            self.assertNotIn("_image_block", by_name)

            # 3. Excluded person in embedded PNG text metadata -> egress_withheld, no image block
            meta_png = _png_bytes(160, 120, meta={"Author": EXCLUDED[0]})
            self.b.prepared_mail_attachment = lambda r, c: (
                ("clean-name.png", meta_png, None)
                if r.key == self.owner.key and c == MAIL_ATT else None
            )
            by_meta = drt.call(self.b, self.owner, {"citation": MAIL_ATT})
            self.assertEqual(by_meta["error"]["code"], "egress_withheld")
            self.assertNotIn("_image_block", by_meta)

        # 4. Excluded person in OCR text -> egress_withheld, no image block
        ocr_photo = _jpeg_bytes(210, 210)
        self.b.prepared_mail_attachment = lambda r, c: (
            ("clean.jpg", ocr_photo, None) if r.key == self.owner.key and c == MAIL_ATT else None
        )
        with mock.patch.object(
            doc_read, "read",
            return_value=doc_read.Reading("image", f"Contact {EXCLUDED[0]}", parts=1, ocr_pages=1),
        ):
            by_ocr = drt.call(self.b, self.owner, {"citation": MAIL_ATT})
        self.assertEqual(by_ocr["error"]["code"], "egress_withheld")
        self.assertNotIn("_image_block", by_ocr)

        # 5. Exclusion guard unavailable -> not_ready, no image block
        self.guard = PeopleExclusion(unavailable="excluded_people_oids_absent")
        with mock.patch.object(doc_read, "read", side_effect=doc_read.Unread("OCR found no words in it.")):
            no_guard = drt.call(self.b, self.owner, {"citation": MAIL_ATT})
        self.assertEqual(no_guard["error"]["code"], "not_ready")
        self.assertNotIn("_image_block", no_guard)

    def test_serve_gate_answer_local_emits_mcp_image_block_without_base64_in_json_text(self):
        photo = _jpeg_bytes(240, 180)
        self.b.prepared_mail_attachment = lambda r, c: (
            ("bottle.jpg", photo, None) if r.key == self.owner.key and c == MAIL_ATT else None
        )
        local_tool = drt.tool(self.b, self.owner)
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host.py"
            host.write_text(textwrap.dedent("""
                import json, sys
                for line in sys.stdin:
                    m = json.loads(line)
                    if "id" not in m:
                        continue
                    r = {"tools": []} if m["method"] == "tools/list" else {"content": [{"type": "text", "text": "{}"}], "isError": False}
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}) + "\\n")
                    sys.stdout.flush()
            """), encoding="utf-8")
            out = io.StringIO()
            req = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "plx.read_document", "arguments": {"citation": MAIL_ATT}},
            }) + "\n"
            with mock.patch.object(doc_read, "read", side_effect=doc_read.Unread("OCR found no words in it.")):
                ags.serve_gate(
                    [], [sys.executable, str(host)], Path(tmp) / "refused.jsonl",
                    stdin=io.StringIO(req), stdout=out,
                    local={"plx.read_document": local_tool},
                )
        lines = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        result = lines[0]["result"]
        self.assertFalse(result["isError"])
        content = result["content"]
        self.assertEqual(len(content), 2)
        self.assertEqual(content[0]["type"], "text")
        self.assertEqual(content[1]["type"], "image")
        self.assertEqual(content[1]["mimeType"], "image/jpeg")
        b64 = content[1]["data"]
        self.assertTrue(len(b64) > 20)
        # Base64 and internal _image_block MUST NOT leak into serialized JSON text
        self.assertNotIn("_image_block", content[0]["text"])
        self.assertNotIn(b64[:32], content[0]["text"])
        parsed_text = json.loads(content[0]["text"])
        self.assertEqual(parsed_text["name"], "bottle.jpg")
        self.assertEqual(
            parsed_text["note"],
            "Image attached for visual inspection (no printed text detected by OCR)",
        )
        # Downstream parsers (ask_refs & parse_stream_json) handle multi-block MCP content cleanly
        self.assertEqual(ask_refs._parsed(content)["name"], "bottle.jpg")
        stream_lines = [
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "tu-1", "name": "mcp__plx__plx_read_document",
                 "input": {"citation": MAIL_ATT}}
            ]}}),
            json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tu-1", "content": content}
            ]}}),
        ]
        parsed_run = ags.parse_stream_json(stream_lines, ["plx.read_document"])
        self.assertEqual(parsed_run.events[0]["result"]["name"], "bottle.jpg")
        self.assertNotIn("_image_block", parsed_run.events[0]["result"])


class RunawayReadLoopGuardTests(unittest.TestCase):
    def _mcp(self, payload: dict, is_error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": is_error}

    def test_many_distinct_reads_never_get_a_stop_note(self):
        # owner 11-23 / 12-02: the number of reads is never a reason to answer; 150
        # distinct, non-empty reads draw no note at all
        guard = ags.ReadLoopGuard()
        for i in range(1, 151):
            res = self._mcp({"row_count": 3, "rows": [{"cells": [i]}], "views": [f"v{i}"]})
            self.assertIsNone(guard.observe("plx.sql", {"sql": f"SELECT * FROM v{i}"}, res))
        for i in range(1, 61):
            got = self._mcp({"citation": f"graph-mail://m/{i}#attachment=a", "text": "x"})
            self.assertIsNone(guard.observe("plx.read_document",
                                            {"citation": f"graph-mail://m/{i}#attachment=a"}, got))

    def test_consecutive_empty_calls_nudge_at_4_and_reset_on_hit(self):
        guard = ags.ReadLoopGuard()
        empty = self._mcp({"documents": []})
        non_empty = self._mcp({"documents": [{"citation": "graph-mail://m/1"}]})
        for i in range(3):
            self.assertIsNone(guard.observe("plx.search", {"query": f"term{i}"}, empty))
        nudge = guard.observe("plx.search", {"query": "term3"}, empty)
        self.assertIsNotNone(nudge)
        assert nudge is not None
        self.assertIn("4 consecutive empty plx.search", nudge)
        self.assertIn("plx.read_document", nudge)
        self.assertNotIn("synthesize", nudge)
        # A non-empty result resets the streak
        self.assertIsNone(guard.observe("plx.search", {"query": "hit"}, non_empty))
        self.assertIsNone(guard.observe("plx.search", {"query": "miss"}, empty))

    def test_repeated_tool_target_pattern_nudges_and_non_read_tools_ignored(self):
        guard = ags.ReadLoopGuard()
        hit = self._mcp({"documents": [{"citation": "graph-mail://m/1"}]})
        for _ in range(5):
            self.assertIsNone(guard.observe("plx.search", {"query": "same query", "sources": ["mail"]}, hit))
        nudge = guard.observe("plx.search", {"query": "same query", "sources": ["mail"]}, hit)
        self.assertIsNotNone(nudge)
        self.assertIn("6 times", nudge)
        # Non-read tools never increment read count or trigger nudges
        before = guard.total_reads
        for tool in ("plx.legs", "plx.prepare_write", "plx.template", "plx.remember"):
            self.assertIsNone(guard.observe(tool, {}, self._mcp({"ok": True})))
        self.assertEqual(guard.total_reads, before)

    def test_serve_gate_injects_nudge_in_tool_result_preserving_all_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host.py"
            host.write_text(textwrap.dedent("""
                import json, sys
                for line in sys.stdin:
                    m = json.loads(line)
                    if "id" not in m:
                        continue
                    if m["method"] == "tools/list":
                        r = {"tools": [{"name": "plx.sql"}]}
                    else:
                        q = (m.get("params") or {}).get("arguments", {}).get("sql", "")
                        r = {"content": [{"type": "text", "text": json.dumps({
                            "row_count": 0, "rows": [], "query_echo": q
                        })}], "isError": False}
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}) + "\\n")
                    sys.stdout.flush()
            """), encoding="utf-8")
            out = io.StringIO()
            reqs = "\n".join(json.dumps({
                "jsonrpc": "2.0", "id": i, "method": "tools/call",
                "params": {"name": "plx.sql", "arguments": {"sql": f"SELECT * FROM t{i}"}},
            }) for i in range(1, 5)) + "\n"
            ags.serve_gate(
                ["plx.sql"], [sys.executable, str(host)], Path(tmp) / "refused.jsonl",
                stdin=io.StringIO(reqs), stdout=out,
            )
        replies = sorted(
            (json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()),
            key=lambda m: m["id"],
        )
        self.assertEqual(len(replies), 4)
        for idx, msg in enumerate(replies, 1):
            self.assertFalse(msg["result"]["isError"])
            body = json.loads(msg["result"]["content"][0]["text"])
            self.assertEqual(body["row_count"], 0)
            self.assertEqual(body["query_echo"], f"SELECT * FROM t{idx}")
            if idx < 4:
                self.assertNotIn("_nudge", body)
            else:
                self.assertIn("_nudge", body)
                self.assertIn("4 consecutive empty plx.sql", body["_nudge"])

    def test_simple_ask_method_mentions_templates_multimodal_docs_and_prepare_write(self):
        method = sa.METHOD
        self.assertIn("plx.template", method)
        self.assertIn("list` -> `clone` -> `plx.edit_document`" if "`list`" in method else "list", method)
        self.assertIn("plx.edit_document", method)
        self.assertIn("plx.read_document", method)
        self.assertIn("reads images", method)
        self.assertIn("plx.prepare_write", sa.PREPARE_TOOLS)
        self.assertIn("plx.prepare_write", sa.CALL_STEPS)
        self.assertLessEqual(len(method), 14_000)
        self.assertLess(len(sa.system_prompt()), sa.PROMPT_MOST)


class AgentAskPrewarmTests(unittest.TestCase):
    TENANT = "11111111-1111-4111-8111-111111111111"
    OID = "44444444-4444-4444-8444-444444444444"

    def setUp(self) -> None:
        with aa._PREWARMED_LOCK:
            aa._PREWARMED.clear()

    def tearDown(self) -> None:
        with aa._PREWARMED_LOCK:
            aa._PREWARMED.clear()

    def _employee_session(self) -> SimpleNamespace:
        emp = SimpleNamespace(kind="employee", tenant_id=self.TENANT, object_id=self.OID)
        return SimpleNamespace(
            employee=emp, email="reader@example.test",
            portal_user_id="u-1", identities=frozenset(),
        )

    def test_agent_for_returns_claude_code_agent_with_spare_and_pool_methods(self):
        ask = aa.AgentAsk(state_dir=Path("."), host_config=Path("x"), secret="s" * 40)
        agent = ask.agent_for(lambda line: None)
        self.assertIsInstance(agent, ags.ClaudeCodeAgent)
        self.assertTrue(callable(getattr(agent, "_start_spare", None)))
        self.assertTrue(callable(getattr(agent, "warm_pool", None)))
        self.assertEqual(agent.helpers, aa.host_helpers())

    def test_prewarm_runs_without_attribute_error_and_rate_limits(self):
        events: list[str] = []
        done = threading.Event()

        class FakeHost:
            ticket_env = "PLX_AGENT_SESSION_TICKET"

            def tools(self):
                events.append("tools")
                return [{"name": "plx.sql"}]

            def mcp_server(self):
                return {"command": sys.executable, "args": ["-c", "pass"], "cwd": ".", "env": {
                    self.ticket_env: "tok-1",
                }}

            def spare_identity(self):
                return ["reader", AgentAskPrewarmTests.OID]

            def warm_identity(self):
                return ["warm", "plx"]

            def close(self):
                events.append("close")
                done.set()

        ask = aa.AgentAsk(state_dir=Path("."), host_config=Path("x"), secret="s" * 40)
        session = self._employee_session()
        records: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("operator_api.ask")
        handler = Capture()
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)

        with mock.patch.dict(os.environ, {"PLX_ASK_SIMPLE": "0"}), \
                mock.patch.object(ask, "host_for", return_value=aa._Catalogued(FakeHost(), ("k",))), \
                mock.patch.object(ags.SPARES, "start", side_effect=lambda *a, **k: events.append("start_spare")), \
                mock.patch.object(ags.SPARES, "start_warm", side_effect=lambda *a, **k: events.append("start_warm")), \
                mock.patch("operator_api.serving.memory_available_gb", return_value=24.0), \
                mock.patch.object(ags, "warm_hosts", return_value=1):
            started = ask.prewarm(session)
            self.assertTrue(started)
            self.assertTrue(done.wait(timeout=5.0), "prewarm background thread did not finish")
            # Second immediate call is rate-limited
            self.assertFalse(ask.prewarm(session))

        self.assertIn("tools", events)
        self.assertIn("start_spare", events)
        self.assertIn("start_warm", events)
        self.assertIn("close", events)
        for msg in records:
            self.assertNotIn("AttributeError", msg)
            self.assertNotIn('"prewarm": "failed"', msg)

        # Non-employee session fails closed cleanly
        with mock.patch.dict(os.environ, {"PLX_ASK_SIMPLE": "0"}):
            self.assertFalse(ask.prewarm(SimpleNamespace(employee=None, email="x@example.test")))

    def test_prewarm_skips_idle_investigate_hosts_under_simple_ask_but_keeps_lazy_boot(self):
        ask = aa.AgentAsk(state_dir=Path("."), host_config=Path("x"), secret="s" * 40)
        session = self._employee_session()
        host_calls: list[str] = []

        class LazyHost:
            def call(self, name, arguments):
                host_calls.append(name)
                return {"status": "resolved", "text": "ok"}

            def close(self):
                host_calls.append("close")

        for env_val in (None, "1", "true"):
            clean_env = {k: v for k, v in os.environ.items() if k != "PLX_ASK_SIMPLE"}
            if env_val is not None:
                clean_env["PLX_ASK_SIMPLE"] = env_val
            with mock.patch.dict(os.environ, clean_env, clear=True), \
                    mock.patch.object(ask, "host_for", side_effect=AssertionError("eager host_for")), \
                    mock.patch.object(ags.SPARES, "start", side_effect=AssertionError("eager spare")), \
                    mock.patch.object(ags.SPARES, "start_warm", side_effect=AssertionError("eager warm")):
                self.assertFalse(ask.prewarm(session), f"PLX_ASK_SIMPLE={env_val!r}")

        # Lazy on-demand boot via read_source -> host_for still works under Simple Ask
        with mock.patch.dict(os.environ, {"PLX_ASK_SIMPLE": "1"}), \
                mock.patch.object(ask, "host_for", return_value=LazyHost()):
            got = ask.read_source(session, "original://doc/1")
        self.assertEqual(got["status"], "resolved")
        self.assertEqual(host_calls, ["plx.read", "close"])


if __name__ == "__main__":
    unittest.main()
