"""The handover switch (deploy/ops/handover/handover.py) on a temporary root: the dry run
changes nothing and names every removal; apply refuses on blockers and without a person; a
full apply then undo puts the agent account back exactly; odd config fails closed."""
from __future__ import annotations

import grp
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "deploy" / "ops" / "handover"


def _load():
    spec = importlib.util.spec_from_file_location("plx_handover", TOOL / "handover.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


H = _load()
doors = H.doors


def _pw(name, uid, gid, home):
    return pwd.struct_passwd((name, "x", uid, gid, "", home, "/bin/bash"))


class FakeBox:
    """A host under a temp root: users, groups, systemd units, Postgres answers."""

    def __init__(self, root: Path):
        self.root = root
        self.users = {"agent": _pw("agent", 4000, 4000, "/home/agent"),
                      "vince": _pw("vince", 1001, 1001, "/home/vince"),
                      "postgres": _pw("postgres", 111, 114, "/var/lib/postgresql")}
        self.groups = {"agent": [4000, []], "vince": [1001, []], "sudo": [27, ["agent"]],
                       "plx-state": [987, ["agent"]]}
        self.unit_users = {"plx-api.service": "plx-workbench", "plx-ingest.service": "plx-svc"}
        self.password = {"vince": "P", "agent": "L"}
        self.role = {"super": True, "member_of": ["pg_read_all_data"]}
        self.grants = [["biz", "emails", "SELECT"]]
        self.owned = "0"
        self.sql_log: list[str] = []
        self.cmd_log: list[list[str]] = []

    def passwd(self, name):
        return self.users[name]

    def grp_all(self):
        return [grp.struct_group((n, "x", gid, list(mem))) for n, (gid, mem) in self.groups.items()]

    def runner(self, argv):
        self.cmd_log.append(argv)
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")  # noqa: E731
        if argv[:2] == ["systemctl", "list-units"]:
            return ok("\n".join(f"{u} loaded active running x" for u in self.unit_users))
        if argv[:2] == ["systemctl", "show"]:
            return ok("\n\n".join(f"Id={u}\nUser={who}" for u, who in self.unit_users.items()))
        if argv[0] == "passwd":
            return ok(f"{argv[2]} {self.password.get(argv[2], 'L')} 2026-01-01")
        if argv[0] == "crontab":
            return ok("*/20 * * * * sudo -n /usr/local/sbin/x\n")
        if argv[0] == "gpasswd":
            user, group = argv[2], argv[3]
            members = self.groups.setdefault(group, [900 + len(self.groups), []])[1]
            if argv[1] == "-d" and user in members:
                members.remove(user)
            elif argv[1] == "-a" and user not in members:
                members.append(user)
            return ok()
        if argv[0] == "sh" and "useradd" in argv[-1]:
            words = argv[-1].split()
            if "--create-home" in words:
                home = self.root / words[words.index("--home-dir") + 1].lstrip("/")
                home.mkdir(parents=True, exist_ok=True)
                os.chmod(home, 0o777)   # the deploy user's own (tests cannot chown)
            return ok()
        if argv[0] in ("visudo", "groupadd", "sh"):
            return ok()
        if "psql" in argv or argv[:1] == ["runuser"]:
            return ok(self._sql(argv[-1]))
        raise AssertionError(f"unexpected command {argv}")

    def _sql(self, stmt):
        self.sql_log.append(stmt)
        if "pg_shdepend" in stmt:
            return self.owned
        if "aclexplode" in stmt:
            return json.dumps(self.grants)
        if "json_build_object('exists'" in stmt:
            return json.dumps({"exists": True, "super": self.role["super"], "createrole": False,
                               "createdb": False, "replication": False, "bypassrls": False,
                               "member_of": self.role["member_of"]})
        if stmt.startswith("ALTER ROLE"):
            self.role["super"] = " NOSUPERUSER" not in stmt
            return ""
        if stmt.startswith("REVOKE") and " ON " not in stmt:
            self.role["member_of"] = [g for g in self.role["member_of"] if f'"{g}"' not in stmt]
            return ""
        if stmt.startswith("GRANT") and " ON " not in stmt:
            self.role["member_of"].append(stmt.split('"')[1])
            return ""
        if stmt.startswith("REVOKE"):
            self.grants = []
            return ""
        if stmt.startswith("GRANT"):
            schema, name = stmt.split(" ON ")[1].split(" TO ")[0].replace('"', "").split(".")
            self.grants.append([schema, name, stmt.split()[1]])
            return ""
        if "pg_ident_file_mappings" in stmt:
            return "0"
        return ""

    def host(self):
        return doors.Host(root=self.root, state=self.root / "var/lib/plx-doors",
                          log=self.root / "var/log/plx-doors.log", runner=self.runner,
                          psql=["psql"], passwd=self.passwd, groups=self.grp_all)


def _write(root: Path, path: str, text: str, mode=0o644):
    p = root / path.lstrip("/")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    os.chmod(p, mode)
    return p


def _tree(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class HandoverSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.box = FakeBox(self.root)
        r = self.root
        _write(r, "/etc/sudoers.d/90-cloud-init-users", "agent ALL=(ALL) NOPASSWD:ALL\n", 0o440)
        _write(r, "/etc/sudoers", "root ALL=(ALL:ALL) ALL\n%sudo ALL=(ALL:ALL) ALL\n", 0o440)
        _write(r, doors.PG_IDENT, "plx agent plx_api\nplx plx-workbench plx_api\n", 0o640)
        _write(r, "/etc/plx/deploy.env", "PLX_REPO=/var/lib/plx-deploy-mirror/repo.git\n"
               "PLX_DEPLOY_MIRROR_URL=https://github.com/org/repo.git\n", 0o600)
        _write(r, "/etc/plx/live-session.env", "PLX_WORKBENCH_SESSION_SECRET=x\n", 0o600)
        _write(r, "/etc/plx/ingest.env", "PLX_INGEST_STATE=/data/s\n", 0o640)
        _write(r, "/home/agent/.config/plx/plx.env", "AZURE_CLIENT_SECRET=s\n", 0o600)
        _write(r, "/home/agent/.config/plx/workbench-access-link", "https://x/#t\n", 0o600)
        _write(r, "/home/agent/.ssh/plx_spark", "KEY\n", 0o600)
        _write(r, "/home/agent/.ssh/authorized_keys", "ssh-ed25519 AAA owner\n", 0o600)
        _write(r, "/home/agent/.config/gh/hosts.yml", "oauth_token: t\n", 0o600)
        _write(r, "/home/vince/.ssh/authorized_keys", "ssh-ed25519 BBB vince\n", 0o600)
        _write(r, "/etc/systemd/system/plx-ingest.service", "[Service]\nUser=plx-svc\n")
        H._write_config(self.box.host(), dict(H.default_config("agent"), admins=["vince"]))

    def tearDown(self):
        self.tmp.cleanup()

    def run_tool(self, *argv, gate=lambda cfg: None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = H.main(list(argv), host=self.box.host(), gate=gate)
        return rc, out.getvalue(), err.getvalue()

    def test_plan_changes_nothing_and_names_every_removal(self):
        before = _tree(self.root)
        rc, out, _ = self.run_tool("plan")
        self.assertEqual(rc, 0, out)
        self.assertEqual(_tree(self.root), before)
        self.assertEqual(self.box.sql_log and [s for s in self.box.sql_log
                                               if s.split()[0] in ("ALTER", "REVOKE", "GRANT")], [])
        for needle in ("agent's sudo rules out of /etc/sudoers.d/90-cloud-init-users",
                       "gpasswd -d agent sudo", "gpasswd -d agent plx-state",
                       'ALTER ROLE "agent" NOSUPERUSER', 'REVOKE "pg_read_all_data"',
                       'REVOKE SELECT ON "biz"."emails"', "peer maps (1) removed",
                       "/home/agent/.config/plx ->", "/home/agent/.ssh/plx_spark ->",
                       "/home/agent/.config/gh/hosts.yml ->", "authorized_keys ->",
                       "builder_data_identity off", "dry run: nothing changed"):
            self.assertIn(needle, out)

    def test_apply_refuses_while_a_service_runs_as_the_agent(self):
        self.box.unit_users["plx-delta.service"] = "agent"
        _write(self.root, "/etc/systemd/system/plx-delta.service",
               "[Service]\nEnvironmentFile=/home/agent/.config/plx/plx.env\n")
        before = _tree(self.root)
        rc, out, err = self.run_tool("apply")
        self.assertEqual(rc, 1)
        self.assertIn("1 services still run as agent", out)
        self.assertIn("plx-delta.service uses /home/agent/.config/plx/plx.env", out)
        self.assertEqual(_tree(self.root), before)
        self.assertTrue(self.box.role["super"])

    def test_apply_refuses_without_an_admin_with_a_password(self):
        H._write_config(self.box.host(), dict(H.load_config(self.box.host()), admins=["agent"]))
        rc, out, _ = self.run_tool("check")
        self.assertEqual(rc, 1)
        self.assertIn("no admin named", out)
        H._write_config(self.box.host(), dict(H.load_config(self.box.host()), admins=["vince"]))
        self.box.password["vince"] = "L"
        rc, out, _ = self.run_tool("check")
        self.assertIn("admin vince has no password", out)

    def test_a_readable_secret_outside_the_home_blocks(self):
        _write(self.root, "/etc/plx/portal.env", "PORTAL_PASSWORD=p\n", 0o644)
        rc, out, _ = self.run_tool("check")
        self.assertEqual(rc, 1)
        self.assertIn("agent would still read /etc/plx/portal.env", out)
        self.assertNotIn("ingest.env", out)          # settings, not secrets, and not readable

    def test_the_gate_refusal_changes_nothing(self):
        before = _tree(self.root)
        rc, _, err = self.run_tool("apply", gate=lambda cfg: "needs a terminal")
        self.assertEqual(rc, 2)
        self.assertIn("needs a terminal", err)
        logs = lambda t: {k: v for k, v in t.items()  # noqa: E731
                          if k != "var/log/plx-doors.log" and not k.startswith("var/lib/plx-doors/")}
        self.assertEqual(logs(_tree(self.root)), logs(before))
        self.assertTrue(self.box.role["super"])

    def test_apply_then_undo_puts_the_agent_back_exactly(self):
        moved = ["home/agent/.config/plx/plx.env", "home/agent/.ssh/plx_spark",
                 "home/agent/.ssh/authorized_keys", "home/agent/.config/gh/hosts.yml",
                 "home/agent/.config/plx/workbench-access-link"]
        before = _tree(self.root)
        rc, out, err = self.run_tool("apply")
        self.assertEqual(rc, 0, out + err)
        for rel in moved:
            self.assertFalse((self.root / rel).exists(), rel)
            self.assertTrue((self.root / "var/lib/plx-handover/agent-files" / rel).exists(), rel)
        self.assertNotIn("agent ALL", "".join(
            l for l in (self.root / "etc/sudoers.d/90-cloud-init-users").read_text().splitlines(True)
            if not l.startswith("#")))
        self.assertIn("%plx-admins ALL=(ALL:ALL) ALL",
                      (self.root / "etc/sudoers.d/80-plx-admins").read_text())
        self.assertIn("plx-deploy ALL=(root) NOPASSWD: /usr/local/sbin/plx-deploy-run",
                      (self.root / "etc/sudoers.d/81-plx-deploy").read_text())
        self.assertFalse(self.box.role["super"])
        self.assertEqual(self.box.role["member_of"], [])
        self.assertEqual(self.box.grants, [])
        self.assertNotIn("agent", self.box.groups["sudo"][1] + self.box.groups["plx-state"][1])
        self.assertIn("vince", self.box.groups["plx-admins"][1])
        cfg = H.load_config(self.box.host())
        self.assertEqual((cfg["state"], cfg["builder_data_identity"]), ("handed-over", "off"))
        self.assertEqual(self.run_tool("verify")[0], 0)

        rc, out, err = self.run_tool("undo")
        self.assertEqual(rc, 0, out + err)
        after = _tree(self.root)
        for rel, digest in before.items():
            if rel in ("etc/plx/handover.json", "var/log/plx-doors.log") or "journal" in rel:
                continue
            self.assertEqual(after.get(rel), digest, rel)
        # the people keep sudo through an undo; the agent has its old access again
        self.assertIn("%plx-admins", (self.root / "etc/sudoers.d/80-plx-admins").read_text())
        self.assertTrue(self.box.role["super"])
        self.assertEqual(self.box.role["member_of"], ["pg_read_all_data"])
        self.assertEqual(self.box.grants, [["biz", "emails", "SELECT"]])
        self.assertIn("agent", self.box.groups["sudo"][1])
        self.assertIn("agent", self.box.groups["plx-state"][1])
        cfg = H.load_config(self.box.host())
        self.assertEqual((cfg["state"], cfg["builder_data_identity"]), ("building", "on"))

    def test_after_apply_the_pipeline_builds_from_the_real_paths(self):
        """apply's own user-creation step, then a build check in the fake root at the real
        paths: nothing the switch creates may sit between root and the mirror."""
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        for d in [self.root, *[p for p in self.root.rglob("*") if p.is_dir()]]:
            os.chmod(d, 0o755)
        work, upstream = self.root / "src", self.root / "upstream.git"
        _git("init", "-q", "-b", "main", str(work))
        (work / "a").write_text("a")
        _git("add", "a", cwd=work)
        _git("commit", "-q", "-m", "a", cwd=work)
        sha = _git("rev-parse", "HEAD", cwd=work)
        _git("clone", "-q", "--bare", str(work), str(upstream))
        rc, out, err = self.run_tool("apply")
        self.assertEqual(rc, 0, out + err)
        # the hosted URL stands in for a local upstream from here on (no network in tests)
        _write(self.root, "/etc/plx/deploy.env", f"PLX_REPO={H.deploy_mirror.MIRROR}\n"
               f"PLX_DEPLOY_MIRROR_URL={upstream}\n", 0o600)
        self.assertTrue(any("useradd" in " ".join(a) for a in self.box.cmd_log))
        H.deploy_mirror.check(self.root / "etc/plx/deploy.env", sha, owner=os.geteuid(),
                              home=str(self.root), url_ok=lambda u: u == str(upstream),
                              top=self.root)
        self.assertTrue((self.root / H.deploy_mirror.MIRROR.lstrip("/") / "HEAD").is_file())

    def test_odd_config_fails_closed(self):
        for bad in ({"state": "maybe"}, {"extra": 1}, {"builder_data_identity": "partly"},
                    {"admins": "vince"}):
            cfg = dict(H.default_config("agent"), admins=["vince"])
            cfg.update(bad)
            (self.root / H.CONFIG.lstrip("/")).write_text(json.dumps(cfg))
            rc, _, err = self.run_tool("plan")
            self.assertEqual(rc, 1, bad)
            self.assertIn("refused", err)
        (self.root / H.CONFIG.lstrip("/")).unlink()
        rc, _, err = self.run_tool("status")
        self.assertEqual(rc, 1)
        self.assertIn("missing", err)


class AgentOwnedPaths(unittest.TestCase):
    """A host file naming anything the agent account owns (outside sealed releases) blocks."""

    def test_root_unit_reading_the_agent_checkout_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            box = FakeBox(root)
            me = os.geteuid()          # the agent owns what this test creates
            box.users["agent"] = _pw("agent", me, me, "/home/agent")
            box.groups["agent"] = [me, []]
            (root / "data/OntologyProject/deploy").mkdir(parents=True)
            (root / "data/plx-releases/current").mkdir(parents=True)
            _write(root, "/etc/systemd/system/plx-root-job.service",
                   "[Service]\nExecStart=/data/OntologyProject/deploy/x.sh\n"
                   "WorkingDirectory=/data/plx-releases/current\nExecStart=/usr/bin/true\n")
            _write(root, "/etc/plx/deploy.env", "PLX_REPO=/data/OntologyProject\n", 0o600)
            H._write_config(box.host(), dict(H.default_config("agent"), admins=["vince"]))
            found = H._agent_owned_references(box.host(), me, "/home/agent")
            named = {path for ref, path in found if ref.endswith("plx-root-job.service")}
            self.assertIn("/data/OntologyProject/deploy/x.sh", named)
            self.assertNotIn("/data/plx-releases/current", named)
            self.assertNotIn("/usr/bin/true", named)
            out = "\n".join(H.blockers(box.host(), H.load_config(box.host())))
            self.assertIn("plx-root-job.service uses /data/OntologyProject/deploy/x.sh", out)
            self.assertIn("PLX_REPO must be the root-owned mirror", out)


def _git(*args, cwd=None):
    env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


class DeployMirror(unittest.TestCase):
    """plx-deploy-run's source: root's bare mirror of the pinned upstream's main. The agent's
    checkout and its git config, hooks and remotes have no say."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.top = Path(self.tmp.name)
        os.chmod(self.top, 0o755)
        self.dm = H.deploy_mirror
        work = self.top / "work"
        _git("init", "-q", "-b", "main", str(work))
        (work / "a").write_text("a")
        _git("add", "a", cwd=work)
        _git("commit", "-q", "-m", "a", cwd=work)
        self.main_sha = _git("rev-parse", "HEAD", cwd=work)
        _git("checkout", "-q", "-b", "feature", cwd=work)
        (work / "b").write_text("b")
        _git("add", "b", cwd=work)
        _git("commit", "-q", "-m", "b", cwd=work)
        self.feature_sha = _git("rev-parse", "HEAD", cwd=work)
        self.upstream = self.top / "upstream.git"
        _git("clone", "-q", "--bare", str(work), str(self.upstream))
        # the agent's checkout: a fake "main" on its origin, and git config/hooks that would
        # run code if anything ran git in it
        self.marker = self.top / "pwned"
        agent = self.top / "agent"
        _git("clone", "-q", str(self.upstream), str(agent))
        fake = self.top / "fake.git"
        _git("clone", "-q", "--bare", str(work), str(fake))
        _git("--git-dir", str(fake), "update-ref", "refs/heads/main", self.feature_sha)
        cfg = agent / ".git" / "config"
        cfg.write_text(cfg.read_text() + (
            f"[core]\n\tsshCommand = touch {self.marker}\n\tfsmonitor = touch {self.marker}\n"
            f"[remote \"origin\"]\n\turl = {fake}\n\tuploadpack = touch {self.marker}; git-upload-pack\n"))
        for hook in ("post-merge", "reference-transaction", "post-checkout"):
            h = agent / ".git" / "hooks" / hook
            h.write_text(f"#!/bin/sh\ntouch {self.marker}\n")
            os.chmod(h, 0o755)
        self.agent = agent
        self.mirror = H.deploy_mirror.MIRROR               # the real path, under the fake root
        self.on_disk = self.top / self.mirror.lstrip("/")
        (self.top / "var/lib").mkdir(parents=True)
        os.chmod(self.top / "var", 0o755)
        os.chmod(self.top / "var/lib", 0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def env_file(self, repo, url):
        p = self.top / "deploy.env"
        p.write_text(f"PLX_REPO={repo}\nPLX_DEPLOY_MIRROR_URL={url}\n")
        os.chmod(p, 0o600)
        return p

    def check(self, env_file, sha):
        return self.dm.check(env_file, sha, mirror=self.mirror, owner=os.geteuid(),
                             home=str(self.top), url_ok=lambda u: u == str(self.upstream),
                             top=self.top)

    def test_a_main_sha_passes_and_a_branch_sha_is_refused(self):
        env = self.env_file(self.mirror, str(self.upstream))
        self.check(env, self.main_sha)
        with self.assertRaises(self.dm.Refused) as caught:
            self.check(env, self.feature_sha)
        self.assertIn("not on main", str(caught.exception))
        with self.assertRaises(self.dm.Refused):
            self.check(env, "0" * 40)
        with self.assertRaises(self.dm.Refused):
            self.check(env, "main")

    def test_the_agent_checkout_has_no_effect(self):
        # pointing the pipeline at the agent's checkout is refused before any git runs
        with self.assertRaises(self.dm.Refused) as caught:
            self.check(self.env_file(self.agent, str(self.upstream)), self.feature_sha)
        self.assertIn("PLX_REPO must be the root-owned mirror", str(caught.exception))
        # its fake "main" does not count, and its config and hooks never run
        env = self.env_file(self.mirror, str(self.upstream))
        with self.assertRaises(self.dm.Refused):
            self.check(env, self.feature_sha)
        self.check(env, self.main_sha)
        self.assertFalse(self.marker.exists())

    def test_settings_fail_closed(self):
        dm = self.dm
        ok = {"PLX_REPO": dm.MIRROR, "PLX_DEPLOY_MIRROR_URL": "https://github.com/o/r.git"}
        self.assertEqual(dm.check_settings(ok, dm.MIRROR, 0), "https://github.com/o/r.git")
        for bad in ({"PLX_DEPLOY_MIRROR_URL": "/data/OntologyProject"},
                    {"PLX_DEPLOY_MIRROR_URL": "file:///data/OntologyProject"},
                    {"PLX_DEPLOY_MIRROR_URL": "https://github.com/o/r.git --upload-pack=x"},
                    {"PLX_REPO": "/data/OntologyProject"}, {"SOMETHING_ELSE": "1"},
                    {"PLX_NODE": str(self.top)}):
            with self.assertRaises(dm.Refused, msg=bad):
                dm.check_settings(dict(ok, **bad), dm.MIRROR, 0)

    def test_a_mirror_someone_else_could_write_is_refused(self):
        env = self.env_file(self.mirror, str(self.upstream))
        self.check(env, self.main_sha)
        os.chmod(self.on_disk / "config", 0o666)
        with self.assertRaises(self.dm.Refused) as caught:
            self.check(env, self.main_sha)
        self.assertIn("not root's alone", str(caught.exception))


class HumanGate(unittest.TestCase):
    cfg = dict(H.default_config("agent"), admins=["vince", "agent"])

    def gate(self, **kw):
        base = dict(environ={"SUDO_USER": "vince"}, isatty=lambda: True,
                    ask=lambda _p: "hand over box", proc=Path("/nonexistent"), pid=1,
                    hostname="box", euid=0)
        base.update(kw)
        return H.human_gate(self.cfg, **base)

    def test_only_a_listed_person_at_a_terminal_who_confirms(self):
        self.assertIsNone(self.gate())
        self.assertIn("as root", self.gate(euid=1000))
        self.assertIn("agent account", self.gate(environ={"SUDO_USER": "agent"}))
        self.assertIn("own admin account", self.gate(environ={}))
        self.assertIn("not an admin", self.gate(environ={"SUDO_USER": "mallory"}))
        self.assertIn("terminal", self.gate(isatty=lambda: False))
        self.assertEqual(self.gate(ask=lambda _p: "yes"), "not confirmed")

    def test_refused_under_an_agent_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            for pid, ppid, cmd in ((300, 200, b"python3\0handover.py\0apply"),
                                   (200, 100, b"bash\0-c\0x"),
                                   (100, 1, b"/home/a/.local/bin/claude\0--continue")):
                (proc / str(pid)).mkdir()
                (proc / str(pid) / "cmdline").write_bytes(cmd)
                (proc / str(pid) / "stat").write_text(f"{pid} (x) S {ppid} 0 0")
            self.assertIn("agent session", self.gate(proc=proc, pid=300))


class DeployRun(unittest.TestCase):
    def test_refuses_without_root(self):
        if os.geteuid() == 0:
            self.skipTest("runs as root")
        done = subprocess.run(["bash", str(TOOL / "plx-deploy-run"), "status"],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn("run through sudo", done.stderr)


if __name__ == "__main__":
    unittest.main()
