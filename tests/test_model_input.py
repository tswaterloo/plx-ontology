"""Nothing reaches a model unmasked (security plan 12-14 part D).

By construction: a model process is started only through ``card_text.run_model`` (the
``subprocess.run`` shape) or ``card_text.spawn_model`` (a spawn callable), which mask every
argv string, the stdin input and every text argument with ``mask_model``; tool results go
out through the MCP hosts' ``mask_model_in`` / ``masked_mcp_line``; the Messages API body
through ``mask_model_in`` in ``messages_planner``.

* ``RatchetTests`` scan every product directory: a function that builds a ``claude -p``
  argv (a list holding ``-p`` and a CLI flag) and starts it any other way (a call taking that
  argv first, or any ``input=`` call that is not ``run_model``) fails, naming the place.
Evidence: isolated-fixture (the real tree; fake runners)."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
DIRS = ("operating", "operator_api", "integrations", "evals", "tools", "scripts", "deploy")
CLI_FLAGS = {"--setting-sources", "--output-format", "--max-turns", "--no-session-persistence",
             "--tools", "--model", "--input-format", "--strict-mcp-config", "--mcp-config",
             "--allowedTools", "--allowed-tools", "--system-prompt"}
ENTRIES = {"run_model", "spawn_model"}
# calls that take a claude argv but start nothing, or start through an entry that masks by
# construction (each checked in ``EntryTests``): (file, function, callee) -> why
NOT_A_START = {
    ("operating/general_answer.py", "claude_call", "_asked"):
        "the reuse ledger's key text; nothing starts",
    ("operating/general_answer.py", "claude_call", "_claude_reply"):
        "runs the process through run_model (scanned on its own)",
    ("operating/query_understanding.py", "__call__", "join"):
        "the reuse ledger's text; the process starts through spawn_model",
    ("operating/agent_session.py", "_attached", "?"):
        "WarmProcess: masks its argv and every turn's text with mask_model (EntryTests)",
    ("operating/agent_session.py", "_attached", "spawn"):
        "the session's own spawn: masks argv and fed input with mask_model (EntryTests)",
}
SIN = "employee SIN 130 692 544"
BANK = "bank account number 1234567 transit 12345"


def _claude_list(node: ast.AST) -> bool:
    if not isinstance(node, (ast.List, ast.Tuple)):
        return False
    said = {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    return "-p" in said and bool(said & CLI_FLAGS)


def _callee(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def violations() -> list[str]:
    found = []
    for top in DIRS:
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or path.name.startswith("test_"):
                continue
            try:
                tree = ast.parse(path.read_text("utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not any(_claude_list(n) for n in ast.walk(fn)):
                    continue
                argv_names = set()
                for n in ast.walk(fn):
                    if isinstance(n, ast.Assign) and _claude_list(n.value):
                        argv_names |= {t.id for t in n.targets if isinstance(t, ast.Name)}
                for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
                    first = call.args[0] if call.args else None
                    takes_argv = first is not None and (
                        _claude_list(first)
                        or (isinstance(first, ast.Name) and first.id in argv_names))
                    has_input = any(k.arg == "input" for k in call.keywords)
                    if (takes_argv or has_input) and _callee(call) not in ENTRIES \
                            and (rel, fn.name, _callee(call) or "?") not in NOT_A_START:
                        found.append(f"{rel}:{call.lineno} {fn.name}: {_callee(call) or '?'}")
    return found


class RatchetTests(unittest.TestCase):
    def test_every_model_process_starts_through_the_masked_entry(self):
        self.assertEqual([], violations(), "start model processes with card_text.run_model "
                                           "or spawn_model (they mask the input)")

    def test_the_scan_catches_a_raw_start(self):
        src = ("import subprocess\ndef ask(text):\n    argv = ['claude', '-p', '--tools', '']\n"
               "    return subprocess.run(argv, input=text)\n")
        tree = ast.parse(src)
        fn = tree.body[1]
        self.assertTrue(any(_claude_list(n) for n in ast.walk(fn)))
        calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
        self.assertEqual([_callee(c) for c in calls if c.args], ["run"])


class EntryTests(unittest.TestCase):
    """The session entries ``NOT_A_START`` names mask with mask_model (not the screen mask)."""

    def calls_in(self, path: str, name: str) -> set:
        tree = ast.parse((ROOT / path).read_text("utf-8"))
        out = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == name:
                for n in ast.walk(node):
                    if isinstance(n, ast.Name):
                        out.add(n.id)
        return out

    def test_the_session_entries_mask_for_the_model(self):
        warm = self.calls_in("operating/agent_session.py", "WarmProcess")
        self.assertIn("mask_model", warm)
        self.assertNotIn("mask_served", warm)
        # every session spawn (``_spawn``, ``silence_spawn``, ``streaming_spawn``) runs
        # through ``_stream``, which masks the argv and the fed input
        stream = self.calls_in("operating/agent_session.py", "_stream")
        self.assertIn("mask_model", stream)
        self.assertNotIn("mask_served", stream)


class BoundaryTests(unittest.TestCase):
    def clean(self, got: str) -> None:
        self.assertNotIn("692", got)
        self.assertNotIn("1234567", got)

    def test_run_model_and_spawn_model_mask_everything_textual(self):
        from operating.card_text import run_model, spawn_model
        seen = {}
        run_model(["claude", "-p", SIN], input=BANK,
                  runner=lambda argv, **kw: seen.update(argv=argv, **kw))
        self.clean(json.dumps(seen))
        bytes_in = run_model(["claude"], input=BANK.encode(), runner=lambda a, **kw: kw["input"])
        self.clean(bytes_in.decode())
        got = spawn_model(lambda *a, **k: (a, k), ["claude", "-p"], {"HOME": "/h"}, 5.0, SIN,
                          prompt=BANK)
        self.clean(json.dumps(got))

    def test_the_reviewers_reproduction_the_commitments_reader(self):
        from operating import autopilot_commitments as ac
        seen = {}

        class Done:
            stdout = json.dumps({"result": json.dumps({"commits": []})})

        def runner(argv, **kw):
            seen.update(argv=argv, input=kw.get("input"))
            return Done()
        ac.model_commitments(f"Hi, {SIN}. Pay to {BANK}.", call=runner)
        self.assertIn("•••-•••-544", seen["input"])
        self.clean(seen["input"])

    def test_the_messages_api_body_is_masked(self):
        from operating.messages_planner import MessagesPlanner
        sent = []

        def transport(url, headers, body, timeout):
            sent.append(body.decode("utf-8"))
            return iter(())
        planner = MessagesPlanner(key="k", model="m", transport=transport)
        planner({"question": f"what about {SIN}", "transcript": [], "tools": [],
                 "context": BANK})
        self.assertTrue(sent)
        self.clean(sent[0])

    def test_tool_results_to_the_model_are_masked(self):
        from operating.card_text import masked_mcp_line
        line = json.dumps({"id": 1, "result": {"content": [{"type": "text",
                                                            "text": f"{SIN}; {BANK}"}]}})
        self.clean(masked_mcp_line(line.encode()).decode())


if __name__ == "__main__":
    unittest.main()
