"""The session's own app tools from the Ask workspace (``operating.local_channel``): the gate
answers the notebook exactly as the model's call is answered (the session's reads plus the
workspace's own), refuses every other tool by name, keeps its socket private, and the host
takes a channel only from a private place. Evidence: isolated-fixture."""
from __future__ import annotations

import os
import stat
import tempfile
import types
import unittest
from pathlib import Path

from operating import local_channel
from operating.agent_session import LocalTool
from operating.mcp_server_calls import CallsMixin


def _notes(args, seen):
    return {"ok": True, "args": args, "seen": [e.get("result") for e in seen]}


class LocalChannelTest(unittest.TestCase):
    def setUp(self) -> None:
        tools = {"plx.notes": LocalTool(spec={"name": "plx.notes"}, call=_notes,
                                        sees_results=True),
                 "plx.remember": LocalTool(spec={"name": "plx.remember"},
                                           call=lambda args: {"ok": True})}
        self.channel = local_channel.LocalChannel.for_session(
            tools, lambda: [{"result": "host-read"}])
        self.addCleanup(self.channel.close)

    def test_the_notebook_sees_the_sessions_reads_and_the_workspaces(self) -> None:
        got = local_channel.call(str(self.channel.path), "plx.notes", {"action": "read"},
                                 [{"result": "sql://" + "a" * 20}])
        self.assertEqual(got, {"ok": True, "args": {"action": "read"},
                               "seen": ["host-read", "sql://" + "a" * 20]})

    def test_any_other_tool_or_shape_is_refused_by_name(self) -> None:
        self.assertEqual(self.channel.notice()["params"]["tools"], ["plx.notes"])
        with self.assertRaisesRegex(RuntimeError, "unknown_tool"):
            local_channel.call(str(self.channel.path), "plx.remember", {})
        self.assertEqual(self.channel.answer({"tool": "plx.notes", "arguments": {},
                                              "reads": ["not an event"]})["error"],
                         "unreadable_request")
        self.assertIsNone(local_channel.LocalChannel.for_session(
            {"plx.remember": object()}, list))

    def test_the_socket_is_private_and_goes_with_the_gate(self) -> None:
        path = Path(self.channel.path)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.channel.close()
        self.assertFalse(path.parent.exists())

    def test_the_host_takes_a_channel_only_from_a_private_place(self) -> None:
        host = types.SimpleNamespace()
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o755)
            CallsMixin._told_local(host, {"socket": os.path.join(d, "x.sock"),
                                          "tools": ["plx.notes"]})
            self.assertFalse(hasattr(host, "_local"))
        CallsMixin._told_local(host, {"socket": str(self.channel.path),
                                      "tools": ["plx.notes", "plx.prepare_write"]})
        self.assertFalse(hasattr(host, "_local"))
        CallsMixin._told_local(host, self.channel.notice()["params"])
        got = CallsMixin._local_call(host, "plx.notes", {"action": "read", "@reads": []})
        self.assertEqual(got["seen"], ["host-read"])
        self.assertEqual(got["args"], {"action": "read"})
        unheld = types.SimpleNamespace()
        self.assertEqual(CallsMixin._local_call(unheld, "plx.notes", {})["error"],
                         "not_in_this_session")


if __name__ == "__main__":
    unittest.main()
