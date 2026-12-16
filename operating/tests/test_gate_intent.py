"""Owner 12-15: the Ask's progress steps were canned host labels ("Checking the business
records", "That read failed"). Every tool the gate lists asks the model for one line saying what
the call is for (``agent_session.INTENT_ARG``); the gate takes it off the call before the host
or anything else reads it, so the host's tools, caches and budgets never see it."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from operating import agent_session

# A stand-in host: lists two tools (one with an ``intent`` argument of its own) and answers
# each call with the arguments it was sent.
FAKE_HOST = r'''
import json, sys
TOOLS = [
    {"name": "plx.sql", "inputSchema": {"type": "object", "additionalProperties": False,
     "properties": {"sql": {"type": "string"}}, "required": ["sql"]}},
    {"name": "plx.own", "inputSchema": {"type": "object",
     "properties": {"intent": {"type": "integer"}}}},
]
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    if message.get("method") == "tools/list":
        result = {"tools": TOOLS}
    else:
        body = {"sent": message["params"].get("arguments")}
        result = {"content": [{"type": "text", "text": json.dumps(body)}], "structuredContent": body}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\n")
    sys.stdout.flush()
'''


class GateIntentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        (self.tmp / "host.py").write_text(FAKE_HOST, encoding="utf-8")
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        self.client_w, self.client_r = os.fdopen(w_in, "w"), os.fdopen(r_out, "r")
        self.thread = threading.Thread(target=agent_session.serve_gate, args=(
            ["plx.sql", "plx.own"], [sys.executable, str(self.tmp / "host.py")],
            self.tmp / "refused"), kwargs={"stdin": os.fdopen(r_in, "r"),
                                           "stdout": os.fdopen(w_out, "w"),
                                           "env": dict(os.environ)}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.client_w.close()
        self.thread.join(30)
        self.client_r.close()

    def _send(self, ident, method, params):
        self.client_w.write(json.dumps({"jsonrpc": "2.0", "id": ident, "method": method,
                                        "params": params}) + "\n")
        self.client_w.flush()
        answer = json.loads(self.client_r.readline())
        self.assertEqual(answer["id"], ident)
        return answer["result"]

    def test_every_tool_asks_what_the_call_is_for_and_the_host_never_sees_it(self):
        listed = {t["name"]: t["inputSchema"] for t in self._send(1, "tools/list", {})["tools"]}
        sql = listed["plx.sql"]
        self.assertEqual(sql["properties"]["intent"]["type"], "string")
        self.assertEqual(sql["required"], ["sql", "intent"])
        # a tool with an argument of that name keeps its own (never overwritten or taken off)
        self.assertEqual(listed["plx.own"]["properties"]["intent"], {"type": "integer"})

        def sent(ident, name, arguments):
            got = self._send(ident, "tools/call", {"name": name, "arguments": arguments})
            return json.loads(got["content"][0]["text"])["sent"]

        self.assertEqual(sent(2, "plx.sql", {"sql": "select 1", "intent": "Counting late POs"}),
                         {"sql": "select 1"})
        self.assertEqual(sent(3, "plx.sql", {"sql": "select 2"}), {"sql": "select 2"})
        self.assertEqual(sent(4, "plx.own", {"intent": 7}), {"intent": 7})


if __name__ == "__main__":
    unittest.main()
