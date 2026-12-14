"""The Ask's own session may search the public web (built-in WebSearch) and nothing else
built in; tiles, background runs, drafts and autopilot never get it; queries show in the
working."""
from __future__ import annotations

import types
import unittest

from operating import agent_session as ag
from operator_api import simple_ask as sa


def _argv(agent) -> list[str]:
    return agent.argv("q", "cfg", ["plx.sql"], [])


def _opt(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


class AskWebSearch(unittest.TestCase):
    asker = types.SimpleNamespace(claude_bin="claude")

    def test_ask_session_has_websearch_only(self) -> None:
        argv = _argv(sa.agent_for(self.asker, web_search=True))
        self.assertEqual(_opt(argv, "--tools"), "WebSearch")
        self.assertIn("WebSearch", _opt(argv, "--allowedTools").split(","))
        # WebFetch is never offered or allowed; the egress guard's hook may name it in its
        # matcher (it screens any web tool that would run: a guard, not a grant)
        self.assertNotIn("WebFetch", _opt(argv, "--tools"))
        self.assertNotIn("WebFetch", _opt(argv, "--allowedTools"))
        rest = " ".join(argv).replace(sa.system_prompt(web=True), "")
        rest = rest.replace(_opt(argv, "--settings"), "") if "--settings" in argv else rest
        self.assertNotIn("WebFetch", rest)
        self.assertIn(sa.WEB_LINE, argv[argv.index("--system-prompt") + 1])

    def test_tile_background_run_has_no_web(self) -> None:
        for kw in ({}, {"run_settings": ("m", None)}, {"run_settings": ("m", None),
                                                       "web_search": True}):
            agent = sa.agent_for(self.asker, **kw)
            argv = _argv(agent)
            self.assertEqual(_opt(argv, "--tools"), "")
            self.assertNotIn("WebSearch", _opt(argv, "--allowedTools"))
            self.assertNotIn(sa.WEB_LINE, argv[argv.index("--system-prompt") + 1])

    def test_assist_and_autopilot_prompt_and_agents_have_no_web(self) -> None:
        self.assertNotIn(sa.WEB_LINE, sa.system_prompt(blocks=False))
        agent = ag.ClaudeCodeAgent(binary="claude")
        self.assertEqual(_opt(_argv(agent), "--tools"), "")

    def test_other_builtin_tools_fail_closed(self) -> None:
        for name in ("WebFetch", "Bash", "Read"):
            agent = ag.ClaudeCodeAgent(binary="claude")
            agent.builtin_tools = (name,)
            with self.assertRaises(ValueError):
                _argv(agent)

    def test_queries_show_in_the_working(self) -> None:
        events = [{"type": "tool_call", "name": "WebSearch",
                   "arguments": {"query": "  OSHA  hand sanitizer  rule "}},
                  {"type": "tool_call", "name": "plx.sql", "arguments": {"query": "x"}},
                  {"type": "tool_call", "name": "WebSearch", "arguments": {}}]
        self.assertEqual(sa.web_queries(events), [
            "Searched the web: OSHA hand sanitizer rule",
            "Searched the web (no query shown)"])


if __name__ == "__main__":
    unittest.main()
