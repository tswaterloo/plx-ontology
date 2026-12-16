"""install.py renders /etc/plx/Caddyfile-funnel (the file plx-caddy runs) from the release's
deploy/Caddyfile plus deploy/caddy/funnel.caddy, reports drift in it, and installs it only
after ``caddy validate`` passes (backup kept, plx-caddy reloaded after the units are in).
Evidence label: ``isolated-fixture`` (temp paths, real caddy binary for validation only; no
live file is read or written)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
from unittest import mock
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOST = Path(__file__).resolve().parents[1] / "deploy" / "ops" / "host"
from tests import caddy_binary

ENV = "PLX_APP_HOST=localhost\nPLX_BIND_ADDRS=127.0.0.1\n"


def setUpModule():
    # the service accounts deploy/service-users.json names, on a test host that lacks them
    from tests import hermetic_accounts
    hermetic_accounts.install()


def tearDownModule():
    from tests import hermetic_accounts
    hermetic_accounts.uninstall()


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"funnel_{name}", HOST / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FunnelInstallTest(unittest.TestCase):
    def setUp(self) -> None:
        self.inst = load("install")
        patch = mock.patch.dict(os.environ, {"PLX_CADDY_BIN": caddy_binary.find()})
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        t = self.tmp
        (t / "caddy.env").write_text(ENV)
        env = t / "deploy.env"
        env.write_text(f"PLX_USER=someone\nPLX_HOME={t / 'home'}\n")
        self.values = self.inst.render.load_env(env)
        self.values.update({
            "PLX_SYSTEMD_DIR": str(t / "system"), "PLX_USER_SYSTEMD_DIR": str(t / "user"),
            "PLX_HOST_D": str(t / "host.d"), "PLX_OPS_LIB": str(t / "lib"),
            "PLX_HOST_OPS": str(t / "var"), "PLX_CONTROL_DIRS": str(t / "control"),
            "PLX_HOST_UNDO_DIR": str(t / "undo"), "PLX_PG_CONF_D": str(t / "none"),
            "PLX_CADDYFILE_FUNNEL": str(t / "etc" / "Caddyfile-funnel"),
            "PLX_CADDY_ENV": str(t / "caddy.env"), "PLX_CADDY_BAK_DIR": str(t / "etc" / "bak")})
        self.layout = self.inst.Layout(self.values)

    def hermetic(self) -> None:
        """The Caddyfile imports the host's certificate files (/etc/plx/caddy-tls.d, readable
        by caddy and root only): a copy pointing at an empty folder, for the real-caddy runs."""
        empty = self.tmp / "tls.d"
        empty.mkdir()
        copy = self.tmp / "Caddyfile"
        copy.write_text(self.inst.CADDYFILE.read_text().replace("/etc/plx/caddy-tls.d/",
                                                               f"{empty}/"))
        self.inst.CADDYFILE = copy

    def steps(self) -> list[list[str]]:
        with tempfile.TemporaryDirectory() as stage:
            return self.inst.install_steps(self.values, self.layout, Path(stage))

    def drift(self) -> list[str]:
        return [ln for ln in self.inst.drift(self.values, self.layout) if "(caddy)" in ln]

    def test_the_rendered_file_is_the_caddyfile_plus_the_funnel_block(self) -> None:
        text = self.inst.funnel_wanted()
        base = (HOST.parents[1] / "Caddyfile").read_text()
        self.assertTrue(text.startswith(base))
        self.assertTrue(text.endswith((HOST.parents[1] / "caddy" / "funnel.caddy").read_text()))
        self.assertIn("http://:8088 {\n\tbind 127.0.0.1\n\timport plx_workbench\n}", text)
        self.assertEqual(text.count("http://:8088"), 1)

    def test_check_reports_missing_differing_and_current(self) -> None:
        self.assertTrue(self.drift()[0].startswith("missing (caddy)"), self.drift())
        self.layout.funnel.parent.mkdir(parents=True)
        self.layout.funnel.write_text(self.inst.funnel_wanted().replace("http://:8088", "http://:9"))
        self.assertTrue(self.drift()[0].startswith("differs (caddy)"), self.drift())
        # the old hand-made file: today's Caddyfile minus a route, funnel block present
        self.layout.funnel.write_text(self.inst.CADDYFILE.read_text().replace(
            "artifact_page", "artifact_gone") + self.inst.FUNNEL.read_text())
        self.assertTrue(self.drift()[0].startswith("differs (caddy)"))
        self.layout.funnel.write_text(self.inst.funnel_wanted())
        self.assertEqual(self.drift(), [])

    def test_a_current_file_is_neither_touched_nor_reloaded(self) -> None:
        self.layout.funnel.parent.mkdir(parents=True)
        self.layout.funnel.write_text(self.inst.funnel_wanted())
        flat = [" ".join(s) for s in self.steps()]
        self.assertFalse([s for s in flat if "Caddyfile-funnel" in s or "reload plx-caddy" in s
                          or "caddy_validate" in s], flat)

    def test_the_steps_validate_first_keep_a_backup_and_reload_after_the_units(self) -> None:
        self.layout.funnel.parent.mkdir(parents=True)
        self.layout.funnel.write_text("old\n")
        steps = self.steps()
        flat = [" ".join(s) for s in steps]
        def index(key: str) -> int:
            return next(i for i, line in enumerate(flat) if key in line)
        validate, backup = index("caddy_validate"), index(".bak-")
        land = index(f"mv -f -T {self.layout.funnel.with_name('.Caddyfile-funnel.new')}")
        reload_ = index("systemctl reload plx-caddy")
        self.assertEqual(validate, 0)
        self.assertLess(validate, backup)
        self.assertLess(backup, land)
        self.assertLess(land, reload_)
        daemon = max(i for i, s in enumerate(flat) if s == "sudo -n systemctl daemon-reload")
        self.assertLess(daemon, reload_)
        # a missing file has nothing to back up
        self.layout.funnel.unlink()
        self.assertFalse([s for s in self.steps() if ".bak-" in " ".join(s)])

    def test_plx_caddy_unit_and_its_funnel_drop_in_are_in_deploy(self) -> None:
        want = self.inst.wanted(self.values, self.layout)["system"]
        self.assertIn("plx-caddy.service", want)
        drop = want["plx-caddy.service.d/zz-funnel-1126.conf"]
        self.assertIn(f"--config /etc/plx/Caddyfile-funnel --adapter caddyfile", drop)
        self.assertIn("ExecReload=/usr/bin/caddy reload --config /etc/plx/Caddyfile-funnel", drop)

    def test_real_caddy_validates_the_rendered_file_and_refuses_a_broken_one(self) -> None:
        self.hermetic()
        staged = self.tmp / "ok"
        staged.write_text(self.inst.funnel_wanted())
        ok = subprocess.run([sys.executable, str(HOST / "caddy_validate.py"), str(staged),
                             str(self.tmp / "caddy.env")], capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        adapted = subprocess.run([caddy_binary.find(), "adapt", "--config", str(staged), "--adapter", "caddyfile"],
                                 capture_output=True, text=True,
                                 env={"PLX_BIND_ADDRS": "127.0.0.1", "PATH": "/usr/bin", "HOME": str(self.tmp)})
        self.assertIn(":8088", adapted.stdout)
        self.assertIn("artifact", adapted.stdout)
        bad = self.tmp / "bad"
        bad.write_text(self.inst.funnel_wanted() + "\nhttp://:8089 {\n\timport no_such_snippet\n}\n")
        run = subprocess.run([sys.executable, str(HOST / "caddy_validate.py"), str(bad),
                              str(self.tmp / "caddy.env")], capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("caddy validate refused", run.stderr)
        # a missing env file fails closed too
        gone = subprocess.run([sys.executable, str(HOST / "caddy_validate.py"), str(staged),
                               str(self.tmp / "nope.env")], capture_output=True, text=True)
        self.assertNotEqual(gone.returncode, 0)

    def test_a_validation_failure_refuses_the_install_and_leaves_the_file(self) -> None:
        self.layout.funnel.parent.mkdir(parents=True)
        self.hermetic()
        self.layout.funnel.write_text("# the running config\n")
        bad = self.tmp / "funnel.caddy"
        bad.write_text("http://:8088 {\n\timport no_such_snippet\n}\n")
        self.inst.FUNNEL = bad
        ran: list[list[str]] = []

        def run(step):
            ran.append(step)
            cmd = step[2:] if step[:2] == ["sudo", "-n"] else step
            if "caddy_validate.py" in " ".join(step):
                return subprocess.run(cmd, capture_output=True)
            return subprocess.CompletedProcess(step, 0)

        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = self.inst.release_install(self.values, self.layout, "r1", run=run,
                                             now="20301231T000000Z")
        self.assertEqual(code, 1)
        self.assertEqual(len(ran), 1, ran)           # stopped at the validation
        self.assertEqual(self.layout.funnel.read_text(), "# the running config\n")
        self.assertIn("step failed", err.getvalue())

    def test_the_whole_install_lands_the_file_and_the_next_check_is_clean(self) -> None:
        self.layout.funnel.parent.mkdir(parents=True)
        self.hermetic()
        self.layout.funnel.write_text("# old\n")
        done: list[str] = []

        def run(step):
            cmd = step[2:] if step[:2] == ["sudo", "-n"] else step
            done.append(" ".join(step))
            if "caddy_validate.py" in done[-1]:
                return subprocess.run(cmd, capture_output=True)
            if any(k in done[-1] for k in ("Caddyfile-funnel", "/etc/bak", "caddy-reload-pending")):
                subprocess.run(cmd, check=True)   # only this file's steps are done for real
            return subprocess.CompletedProcess(step, 0)

        with contextlib.redirect_stdout(io.StringIO()):
            code = self.inst.release_install(self.values, self.layout, "r2", run=run,
                                             now="20301231T000000Z")
        self.assertEqual(code, 0)
        self.assertEqual(self.layout.funnel.read_text(), self.inst.funnel_wanted())
        self.assertEqual([p.read_text() for p in (self.tmp / "etc" / "bak").glob("*.bak-*")],
                         ["# old\n"])
        self.assertTrue(any(s == "sudo -n systemctl reload plx-caddy" for s in done))
        self.assertEqual(self.drift(), [])

    def test_a_failed_reload_is_retried_by_the_next_install(self) -> None:
        self.hermetic()
        self.layout.funnel.parent.mkdir(parents=True)
        self.layout.funnel.write_text("# old\n")
        marker = self.inst.reload_marker(self.layout)

        def run(step):
            cmd = step[2:] if step[:2] == ["sudo", "-n"] else step
            joined = " ".join(step)
            if "systemctl reload" in joined:
                return subprocess.CompletedProcess(step, 1)
            if any(k in joined for k in ("Caddyfile-funnel", "/etc/bak", "caddy-reload-pending",
                                         "caddy_validate.py")):
                subprocess.run(cmd, check=True)
            return subprocess.CompletedProcess(step, 0)

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = self.inst.release_install(self.values, self.layout, "r3", run=run,
                                             now="20301231T000000Z")
        self.assertEqual(code, 1)
        self.assertEqual(self.layout.funnel.read_text(), self.inst.funnel_wanted())
        self.assertTrue(marker.exists())
        self.assertTrue(self.drift()[0].startswith("pending reload (caddy)"), self.drift())
        flat = [" ".join(s) for s in self.steps()]   # file current: only the reload is retried
        self.assertTrue(any(s == "sudo -n systemctl reload plx-caddy" for s in flat))
        self.assertFalse(any("caddy_validate" in s or ".bak-" in s for s in flat))
        self.assertTrue(any(s == f"sudo -n rm -f {marker}" for s in flat))

    def test_the_host_d_copy_of_the_funnel_drop_in_is_retired_so_deploy_is_the_source(self) -> None:
        shadow = self.layout.host_d / "system" / "plx-caddy.service.d" / "zz-funnel-1126.conf"
        shadow.parent.mkdir(parents=True)
        shadow.write_text("[Service]\nExecStart=\nExecStart=/bin/false\n")
        want = self.inst.wanted(self.values, self.layout)["system"]
        self.assertIn("/etc/plx/Caddyfile-funnel",
                      want["plx-caddy.service.d/zz-funnel-1126.conf"])
        self.assertTrue(any("retired drop-in (host.d/system)" in ln and str(shadow) in ln
                            for ln in self.inst.drift(self.values, self.layout)))
        self.assertIn(["rm", "-f", str(shadow)], self.steps())


if __name__ == "__main__":
    unittest.main()
