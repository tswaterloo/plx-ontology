"""Services off the agent's account (RUNBOOK.md, before the handover switch): the unit
renderer's service-user map, the settings drift alarm, and the Postgres owner move's refusals.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))
sys.path.insert(0, str(ROOT / "deploy" / "ops" / "host"))
sys.path.insert(0, str(ROOT / "deploy" / "pg"))
import render  # noqa: E402
import svc_config_drift  # noqa: E402
import handover_owners  # noqa: E402

UNIT = "[Service]\nUser=@PLX_USER@\nGroup=@PLX_GROUP@\nEnvironmentFile=@PLX_SECRETS@/plx.env\n" \
       "Environment=HOME=@PLX_HOME@\n"


def exists(name):
    if name in ("plx-ops", "plx-spark-ops"):
        return object()
    raise KeyError(name)


class ServiceUserRender(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.map = self.tmp / "service-users.json"
        self.map.write_text(json.dumps({"homes": {"plx-ops": "/var/lib/plx-ops-home"},
                                        "units": {"ops-unit-alarm@.service": "plx-ops",
                                                  "plx-tunnel.service": "plx-spark-ops"}}))
        self.values = render.load_env(Path("/nonexistent"), {"USER": "agent",
                                                              "HOME": "/home/agent"})
        self.values["PLX_SECRETS"] = "/etc/plx/svc"

    def test_mapped_unit_and_its_dropins_render_as_the_service_user(self):
        users = render.load_service_users(self.map)
        for rel, user, home in (("ops-unit-alarm@.service", "plx-ops", "/var/lib/plx-ops-home"),
                                ("plx-tunnel.service.d/zz.conf", "plx-spark-ops",
                                 "/var/lib/plx-spark-ops")):
            text = render.render(UNIT, render.values_for(rel, self.values, users, exists))
            self.assertIn(f"User={user}\nGroup={user}\n", text)
            self.assertIn(f"HOME={home}\n", text)
            self.assertIn("EnvironmentFile=/etc/plx/svc/plx.env", text)
            self.assertNotIn("agent", text)

    def test_unmapped_unit_keeps_the_host_user(self):
        users = render.load_service_users(self.map)
        text = render.render(UNIT, render.values_for("plx-delta.service", self.values, users,
                                                     exists))
        self.assertIn("User=agent\nGroup=agent\n", text)

    def test_secrets_default_to_the_home_config_when_the_host_names_none(self):
        values = render.load_env(Path("/nonexistent"), {"USER": "a", "HOME": "/home/a"})
        self.assertEqual(values["PLX_SECRETS"], "/home/a/.config/plx")
        self.assertEqual(values["PLX_SETTINGS"], "/home/a/.config/plx")

    def test_a_mapped_user_without_an_account_fails_closed(self):
        users = {"x.service": {"user": "plx-gone", "home": "/var/lib/plx-gone"}}
        with self.assertRaises(KeyError):
            render.values_for("x.service", self.values, users, exists)

    def test_a_malformed_map_fails_closed(self):
        for units in ({"x.service": "agent"}, {"not a unit": "plx-ops"},
                      {"x.service": ["plx-ops"]}):
            self.map.write_text(json.dumps({"units": units}))
            with self.assertRaises(ValueError, msg=units):
                render.load_service_users(self.map)
        self.map.write_text(json.dumps(["x"]))
        with self.assertRaises(ValueError):
            render.load_service_users(self.map)

    def test_the_repo_map_names_only_existing_units(self):
        users = render.load_service_users()
        names = {rel.split("/", 1)[0] for _, rel in render.sources(False)}
        names |= {p.name for p in (ROOT / "deploy/ops/host/units/system").iterdir()}
        for unit in users:
            self.assertIn(unit, names, f"{unit} in deploy/service-users.json has no template")

    def test_no_system_template_reads_the_agents_home_config(self):
        """Every service unit names its credential and settings files through
        @PLX_SECRETS@/@PLX_SETTINGS@, never @PLX_HOME@/.config/plx/<moved file>."""
        moved = ("plx.env", "workbench-session.env", "proactive.env", "autopilot-people.env",
                 "ai-watcher.env", "backup.env", "excluded-addresses.json", "alert-judge.env")
        for template, rel in render.sources(False):
            text = template.read_text()
            for name in moved:
                self.assertNotIn(f"@PLX_HOME@/.config/plx/{name}", text, rel)


class SettingsDrift(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.svc = self.tmp / "svc.env"
        self.svc.write_text("A=1\n")
        self.agent = self.tmp / "agent.env"

    def lines(self, kind):
        return svc_config_drift.drift({"files": [{"services": str(self.svc),
                                                   "agent": str(self.agent), "kind": kind}]})

    def test_same_copy_is_quiet_and_a_changed_copy_is_named(self):
        self.agent.write_text("A=1\n")
        self.assertEqual(self.lines("copy"), [])
        self.agent.write_text("A=2\n")
        out = self.lines("copy")
        self.assertEqual(len(out), 1)
        self.assertIn(str(self.agent), out[0])

    def test_a_link_replaced_by_a_file_is_drift(self):
        self.agent.symlink_to(self.svc)
        self.assertEqual(self.lines("link"), [])
        self.agent.unlink()
        self.agent.write_text("A=1\n")                # sed -i on the link: same bytes, a file
        self.assertEqual(len(self.lines("link")), 1)

    def test_agent_copy_gone_is_handed_over_but_services_file_gone_is_drift(self):
        self.assertEqual(self.lines("copy"), [])
        self.agent.write_text("A=1\n")
        self.svc.unlink()
        self.assertIn("missing", self.lines("copy")[0])

    def test_unknown_or_empty_manifest_fails_closed(self):
        self.assertEqual(len(svc_config_drift.drift({"files": []})), 1)
        self.assertEqual(len(svc_config_drift.drift({"files": [{"kind": "sync"}]})), 1)
        bad = self.tmp / "m.json"
        bad.write_text("{not json")
        self.assertEqual(svc_config_drift.main(["--manifest", str(bad), "--no-alarm", "--manifest-is-test"]), 2)

    def test_non_root_refuses_out_loud(self):
        with mock.patch.object(svc_config_drift.os, "geteuid", return_value=1000), \
                mock.patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
            self.assertEqual(svc_config_drift.main(["--no-alarm"]), 3)
        self.assertIn("run as root", err.getvalue())

    def test_cli_exit_codes(self):
        manifest = self.tmp / "m.json"
        manifest.write_text(json.dumps({"files": [{"services": str(self.svc),
                                                   "agent": str(self.agent), "kind": "copy"}]}))
        self.agent.write_text("A=1\n")
        self.assertEqual(svc_config_drift.main(["--manifest", str(manifest), "--no-alarm", "--manifest-is-test"]), 0)
        self.agent.write_text("A=3\n")
        self.assertEqual(svc_config_drift.main(["--manifest", str(manifest), "--no-alarm", "--manifest-is-test"]), 1)


class OwnerMoveRefusals(unittest.TestCase):
    def test_extensions_only_move_with_reassign(self):
        with self.assertRaises(ValueError):
            handover_owners.statement("EXTENSION", "vector", "postgres")
        self.assertEqual(handover_owners.statement("VIEW", "biz.x", "postgres"),
                         'ALTER VIEW biz.x OWNER TO "postgres"')

    def test_refuses_while_the_views_refresh_runs(self):
        with mock.patch.object(handover_owners, "refresh_running",
                               return_value=["plx-business-views.service is active"]), \
                mock.patch.object(handover_owners, "inventory") as inv:
            with self.assertRaises(handover_owners.Refused):
                handover_owners.apply("someone", "2s", False, "t")
            inv.assert_not_called()

    def test_the_role_comes_from_the_switch_config_or_nothing(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = tmp / "handover.json"
        with self.assertRaises(handover_owners.Refused):
            handover_owners.agent_role(cfg)                    # missing file
        cfg.write_text(json.dumps({"agent_user": "a"}))
        with self.assertRaises(handover_owners.Refused):
            handover_owners.agent_role(cfg)                    # no agent_role
        cfg.write_text(json.dumps({"agent_role": "a_role"}))
        self.assertEqual(handover_owners.agent_role(cfg), "a_role")

    def test_refuses_to_move_the_superusers_own_objects(self):
        with self.assertRaises(handover_owners.Refused):
            handover_owners.apply("postgres", "2s", True, "t")


if __name__ == "__main__":
    unittest.main()
