"""A job that reads the Ask's standby gets it the way the API does: the API's own
zz-ask-standby.conf (PLX_ASK_STANDBY_DSN plus the tunnel unit), rendered once by
deploy/render.py for every reader. 12-15: plx-people-map.service read only
/etc/plx/workbench-api.env, found no standby named and failed every night ("no standby named").
Evidence label: ``isolated-fixture`` (the deploy/ sources, rendered)."""
from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))
import render  # noqa: E402

API_CONF = f"plx-api.service.d/{render.ASK_STANDBY_DROPIN}"
MODULE = re.compile(r"^ExecStart=.*?\s-m\s+([\w.]+)", re.M)


def rendered() -> dict[str, Path]:
    return {rel: template for template, rel in render.sources(False)}


class StandbyReaderUnitTests(unittest.TestCase):
    def test_every_unit_whose_job_reads_the_ask_standby_gets_the_apis_dropin(self):
        files = rendered()
        readers = []
        for rel, template in files.items():
            if "/" in rel or not rel.endswith(".service"):
                continue
            for module in MODULE.findall(template.read_text()):
                source = ROOT / (module.replace(".", "/") + ".py")
                if source.is_file() and "ask_standby_dsn(" in source.read_text():
                    readers.append(rel)
        self.assertIn("plx-people-map.service", readers)
        for unit in readers:
            with self.subTest(unit=unit):
                self.assertEqual(files.get(f"{unit}.d/{render.ASK_STANDBY_DROPIN}"),
                                 files[API_CONF],
                                 f"{unit} reads the Ask's standby but is not given it")

    def test_the_dropin_names_the_dsn_and_its_tunnel(self):
        text = rendered()[f"plx-people-map.service.d/{render.ASK_STANDBY_DROPIN}"].read_text()
        self.assertIn("Environment=\"PLX_ASK_STANDBY_DSN=", text)
        self.assertIn("Wants=plx-ask-standby-tunnel.service", text)
        self.assertIn("After=plx-ask-standby-tunnel.service", text)


if __name__ == "__main__":
    unittest.main()
