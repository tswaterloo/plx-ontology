"""Every capture child the ingest host starts (operating.ingest_forever) is started as
``python -m <module>``; a circular import that only shows when the module runs as __main__
took the Portal capture down for 11 hours on 2026-12-09 (source_mirror <-> its absence
scans). Each entry point must start, not just import."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRY_POINTS = ("integrations.source_mirror", "integrations.bc_read",
                "integrations.capture_mail", "integrations.graph_read",
                "integrations.knowledge_source", "integrations.mc_sources")


class CaptureEntryPointsStart(unittest.TestCase):
    def test_each_ingest_child_module_starts_as_main(self):
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        for module in ENTRY_POINTS:
            with self.subTest(module=module):
                done = subprocess.run([sys.executable, "-m", module, "--help"], cwd=ROOT,
                                      env=env, capture_output=True, text=True, timeout=120,
                                      stdin=subprocess.DEVNULL)
                # 2 is argparse asking for a subcommand: the module started
                self.assertIn(done.returncode, (0, 2), done.stderr[-400:])
                self.assertNotIn("Traceback", done.stderr)

    def test_the_ingest_host_still_names_exactly_these_children(self):
        text = (ROOT / "operating" / "ingest_forever.py").read_text()
        import re
        named = set(re.findall(r'"-m", "(integrations\.[a-z_]+)"', text))
        self.assertEqual(named - set(ENTRY_POINTS), set(),
                         "a new ingest child: add it to ENTRY_POINTS")


if __name__ == "__main__":
    unittest.main()
