"""Every headless Claude Code call the repo makes leaves no session transcript on disk
(inventory 11-30: 1,068 saved app sessions under the service user's ~/.claude/projects, some
quoting mail; the repo's callers pass --no-session-persistence, the leak was a script outside
the repo). A function that builds a ``claude -p`` argument list (a list holding ``-p`` and a
Claude Code flag) must pass ``--no-session-persistence`` in that function. A list that splices
another argument list in (``[argv[0], "-p", *argv[3:], ...]``) carries that list's flags and is
checked where that list is built."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
DIRS = ("operating", "operator_api", "evals", "integrations", "ontology", "tools", "scripts", "deploy")
CLAUDE_FLAGS = {"--setting-sources", "--output-format", "--tools", "--allowedTools",
                "--max-turns", "--strict-mcp-config", "--input-format"}


def _strings(node: ast.AST) -> set[str]:
    return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def callers() -> list[tuple[str, str, bool]]:
    found = []
    for base in DIRS:
        for path in sorted((ROOT / base).rglob("*.py")):
            if "/tests/" in str(path) or "node_modules" in str(path):
                continue
            tree = ast.parse(path.read_text("utf-8"), str(path))
            for func in ast.walk(tree):
                if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(func):
                    if isinstance(node, ast.List) and not any(
                            isinstance(e, ast.Starred) for e in node.elts):
                        words = _strings(node)
                        if "-p" in words and words & CLAUDE_FLAGS:
                            found.append((str(path.relative_to(ROOT)), func.name,
                                          "--no-session-persistence" in _strings(func)))
                            break
    return found


class NoSessionPersistenceTest(unittest.TestCase):
    def test_every_headless_claude_call_persists_nothing(self):
        found = callers()
        self.assertGreaterEqual(len(found), 10)   # the scan sees the callers (11-30: 14)
        self.assertEqual([f"{p}:{f}" for p, f, ok in found if not ok], [])

    def test_the_proof_test_agent_is_one_of_them(self):
        self.assertIn(("tools/crypto_proof_test.py", "run", True), callers())


if __name__ == "__main__":
    unittest.main()


class TranscriptSweepTest(unittest.TestCase):
    def test_dry_run_counts_and_apply_deletes_only_settled_files(self):
        import importlib.util
        import json
        import os
        import tempfile
        import time
        spec = importlib.util.spec_from_file_location("transcript_sweep", ROOT / "tools" / "transcript_sweep.py")
        sweep = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sweep)
        with tempfile.TemporaryDirectory() as home:
            proj = Path(home) / ".claude" / "projects" / "-data-scratch"
            proj.mkdir(parents=True)
            old, fresh = proj / "a.jsonl", proj / "b.jsonl"
            for path in (old, fresh):
                path.write_text(json.dumps({"type": "user", "entrypoint": "sdk-cli",
                                            "message": "quoted mail alice@example.com"}) + "\n")
            os.utime(old, (time.time() - 3 * 86400,) * 2)
            found = sweep.scan(Path(home))
            out = sweep.summary(found)
            self.assertEqual((out["files"], out["eligible"], out["by_entrypoint"]), (2, 1, {"sdk-cli": 2}))
            self.assertNotIn("alice", json.dumps(out, default=str))   # never the content
            sweep.main(["--home", home, "--apply"])
            self.assertEqual(sorted(p.name for p in proj.iterdir()), ["b.jsonl"])   # still written: kept
