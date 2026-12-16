"""deploy/ops/doors: the doors around the keys as host changes an operator applies.

What is proven here, at the tool's boundary (its CLI over a host tree, a real Postgres and a real
network namespace), never on the live box:
- imds: the rendered nftables rules let the listed uid reach a metadata service and refuse any
  other uid at once, leave the Amazon resolver alone, and reload idempotently (in a network
  namespace, where unprivileged namespaces are allowed);
- every item: `plan` changes nothing, `apply` refuses without --yes or with a blocker, apply then
  undo leaves every file byte for byte as it was, and a re-apply keeps the first "before" record;
- pglog: installed into a throwaway cluster, every setting comes from the privacy file; a file
  the server cannot read is caught before the reload; undo restores the old values; a role
  setting that would override the file is a blocker;
- handover: on a throwaway cluster the agent role loses superuser, plx_rls_full and the wide
  predefined roles, and gets them back on undo; sudo rules and peer maps go and come back; a
  service sharing the agent's user, a readable secrets file or a missing metadata guard blocks;
- aws: the committed CloudFormation file is what the generator prints; only named roles may use
  a key; administrators never decrypt; closing the operator door removes it from every policy;
  every alarm filter fits CloudWatch's 1,024 characters.
"""
from __future__ import annotations

import contextlib
import glob
import grp
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
DOORS = ROOT / "deploy" / "ops" / "doors"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


doors = _load("plx_doors", DOORS / "doors.py")


class FakeRunner:
    """Records every command; answers from a table of (argv prefix -> stdout, code); runs the
    listed real programs (visudo) for real."""

    def __init__(self, answers=None, real=("visudo", "psql")):
        self.calls: list[list[str]] = []
        self.answers = list(answers or [])
        self.real = real

    def __call__(self, argv):
        self.calls.append(list(argv))
        if os.path.basename(argv[0]) in self.real:
            exe = argv[0] if os.path.isabs(argv[0]) else (shutil.which(argv[0]) or f"/usr/sbin/{argv[0]}")
            return subprocess.run([exe, *argv[1:]], capture_output=True, text=True)
        for prefix, out, code in self.answers:
            if argv[:len(prefix)] == list(prefix):
                return subprocess.CompletedProcess(argv, code, out(argv) if callable(out) else out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def run_cli(argv, host) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = doors.main(argv, host=host)
    return code, out.getvalue() + err.getvalue()


def fake_user(name, uid, gid=None, home="/home/x"):
    return pwd.struct_passwd((name, "x", uid, gid or uid, "", home, "/bin/bash"))


def lookup(users):
    def get(name):
        if name not in users:
            raise KeyError(name)
        return users[name]
    return get


class HostTree(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="doors-test-"))
        self.root = self.tmp / "root"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def host(self, runner, **kw):
        return doors.Host(root=self.root, state=self.tmp / "state", log=self.tmp / "doors.log",
                          runner=runner, **kw)

    def write(self, path, text, mode=0o644):
        target = self.root / path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        target.chmod(mode)
        return target


# --------------------------------------------------------------------------------- imds

def _netns_reason() -> str | None:
    for tool in ("unshare", "nft", "ip"):
        if not shutil.which(tool) and not os.path.exists(f"/usr/sbin/{tool}"):
            return f"{tool} not installed"
    probe = subprocess.run(["unshare", "-rn", "sh", "-c", "PATH=$PATH:/usr/sbin; nft list tables"],
                           capture_output=True, text=True)
    if probe.returncode != 0:
        return f"no unprivileged network namespace with nftables here: {probe.stderr.strip()[:120]}"
    return None


NS_SCRIPT = textwrap.dedent("""
    import http.server, json, os, subprocess, sys, threading, socket
    os.environ["PATH"] += ":/usr/sbin:/sbin"
    sh = lambda *a: subprocess.run(a, check=True, capture_output=True, text=True).stdout
    sh("ip", "link", "set", "lo", "up")
    for a in ("169.254.169.254/32", "169.254.169.253/32"):
        sh("ip", "addr", "add", a, "dev", "lo")
    sh("ip", "-6", "addr", "add", "fd00:ec2::254/128", "dev", "lo", "nodad")
    class H(http.server.BaseHTTPRequestHandler):
        def do_PUT(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"token")
        def log_message(self, *a): pass
    class S6(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6
    for cls, addr in ((http.server.ThreadingHTTPServer, "169.254.169.254"),
                      (http.server.ThreadingHTTPServer, "169.254.169.253"), (S6, "fd00:ec2::254")):
        s = cls((addr, 80), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
    probe, allow, deny = sys.argv[1], sys.argv[2], sys.argv[3]
    def ask(url):
        return subprocess.run([sys.executable, "-I", "-c", probe, url], capture_output=True,
                              text=True, timeout=20).stdout.strip()
    out = {"none": ask("http://169.254.169.254/latest/api/token")}
    sh("nft", "-f", allow); sh("nft", "-f", allow)          # loads twice: idempotent
    out["allowed_v4"] = ask("http://169.254.169.254/latest/api/token")
    out["allowed_v6"] = ask("http://[fd00:ec2::254]/latest/api/token")
    out["tables_after_two_loads"] = sh("nft", "list", "tables").split()
    sh("nft", "-f", deny)
    out["refused_v4"] = ask("http://169.254.169.254/latest/api/token")
    out["refused_v6"] = ask("http://[fd00:ec2::254]/latest/api/token")
    out["resolver"] = ask("http://169.254.169.253/latest/api/token")
    out["counter"] = sh("nft", "list", "chain", "inet", "plx_imds", "output")
    print(json.dumps(out))
""")


class ImdsTest(HostTree):
    def test_the_rules_refuse_every_other_uid_in_a_network_namespace(self):
        reason = _netns_reason()
        if reason:
            self.skipTest(reason)
        allow = self.tmp / "allow.nft"
        deny = self.tmp / "deny.nft"
        script = self.tmp / "ns.py"
        # inside the namespace this process is uid 0: allowed {0} vs a set without it
        allow.write_text(doors.Imds.nft_text([0], ["root"]))
        deny.write_text(doors.Imds.nft_text([4242], ["someone-else"]))
        script.write_text(NS_SCRIPT)
        done = subprocess.run(["unshare", "-rn", sys.executable, "-I", str(script), doors.PROBE,
                               str(allow), str(deny)], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        out = json.loads(done.stdout)
        self.assertEqual(out["none"], "reached 200")
        self.assertEqual((out["allowed_v4"], out["allowed_v6"]), ("reached 200", "reached 200"))
        self.assertTrue(out["refused_v4"].startswith("refused"), out["refused_v4"])
        self.assertTrue(out["refused_v6"].startswith("refused"), out["refused_v6"])
        self.assertEqual(out["resolver"], "reached 200")
        self.assertEqual(out["tables_after_two_loads"], ["table", "inet", "plx_imds"])
        self.assertRegex(out["counter"], r"counter packets [1-9]")

    def test_plan_changes_nothing_and_apply_then_undo_restores_every_file(self):
        self.write("/etc/systemd/system/other.service", "[Unit]\n")
        before = tree_bytes(self.root)
        runner = FakeRunner([(["nft", "list", "table"], "", 1)])
        users = {"plx-workbench": fake_user("plx-workbench", 997, 986)}
        host = self.host(runner, passwd=lookup(users),
                         groups=lambda: [])
        args = ["imds", "plan", "--allow-user", "plx-workbench", "--host-d", "/home/u/.config/plx/host.d"]
        code, out = run_cli(args, host)
        self.assertEqual(code, 0, out)
        self.assertIn("dry run: nothing changed", out)
        self.assertEqual(tree_bytes(self.root), before)
        self.assertEqual(runner.calls, [])
        code, out = run_cli(["imds", "apply", "--allow-user", "plx-workbench"], host)
        self.assertEqual(code, 2, out)
        self.assertEqual(tree_bytes(self.root), before)
        code, out = run_cli([*args[:1], "apply", *args[2:], "--yes"], host)
        self.assertEqual(code, 0, out)
        rules = (self.root / "etc/plx/doors/imds-guard.nft").read_text()
        self.assertIn("meta skuid { 0, 997 } accept", rules)
        self.assertTrue((self.root / "home/u/.config/plx/host.d/system/plx-imds-guard.service").is_file())
        self.assertIn(["systemctl", "enable", "--now", "plx-imds-guard.service"], runner.calls)
        self.assertLess(runner.calls.index(["nft", "-c", "-f", "/etc/plx/doors/imds-guard.nft"]),
                        runner.calls.index(["systemctl", "enable", "--now", "plx-imds-guard.service"]))
        code, out = run_cli(["imds", "undo", "--yes"], host)
        self.assertEqual(code, 0, out)
        self.assertEqual(tree_bytes(self.root), before)
        self.assertIn(["nft", "delete", "table", "inet", "plx_imds"], runner.calls)
        self.assertIn("imds: apply done", (self.tmp / "doors.log").read_text())

    def test_verify_counts_only_a_real_refusal_as_refused(self):
        listing = "table inet plx_imds {\n ip daddr 169.254.169.254 meta skuid { 0, 997 } accept\n}\n"
        users = {"plx-workbench": fake_user("plx-workbench", 997)}
        for answer, problems in (("refused URLError", 0), ("", 1), ("reached 200", 1)):
            runner = FakeRunner([(["nft", "list"], listing, 0), (["systemctl", "is-enabled"], "enabled\n", 0),
                                 (["runuser", "-u", "plx-workbench"], "reached 200\n", 0),
                                 (["runuser", "-u", "agentx"], answer, 0)])
            host = self.host(runner, passwd=lookup(users), groups=lambda: [])
            code, out = run_cli(["imds", "verify", "--allow-user", "plx-workbench",
                                 "--probe-refused", "agentx"], host)
            self.assertEqual((code, out.count("PROBLEM")), (problems, problems), (answer, out))

    def test_an_unknown_or_privileged_allowed_user_is_a_blocker(self):
        users = {"tanushx": fake_user("tanushx", 1000)}
        host = self.host(FakeRunner(), passwd=lookup(users),
                         groups=lambda: [grp.struct_group(("sudo", "x", 27, ["tanushx"]))])
        code, out = run_cli(["imds", "apply", "--yes", "--allow-user", "nobody-here"], host)
        self.assertEqual(code, 1)
        self.assertIn("no such user: nobody-here", out)
        code, out = run_cli(["imds", "apply", "--yes", "--allow-user", "tanushx"], host)
        self.assertEqual(code, 1)
        self.assertIn("root-equivalent group", out)
        self.assertEqual(tree_bytes(self.root), {})


# ------------------------------------------------------------------------- hygiene, swap

class HygieneSwapTest(HostTree):
    def test_hygiene_records_the_first_values_and_undo_puts_them_back(self):
        values = {"kernel.core_pattern": "core", "fs.suid_dumpable": "2"}
        runner = FakeRunner([(["sysctl", "-n", k], v + "\n", 0) for k, v in values.items()])
        host = self.host(runner)
        before = tree_bytes(self.root)
        for _ in range(2):      # a re-apply keeps the first record
            code, out = run_cli(["hygiene", "apply", "--yes"], host)
            self.assertEqual(code, 0, out)
            runner.answers[:0] = [(["sysctl", "-n", "kernel.core_pattern"], "|/bin/false\n", 0)]
        record = json.loads((self.root / "etc/plx/doors/sysctl-before.json").read_text())
        self.assertEqual(record, values)
        api = (self.root / "etc/systemd/system/plx-api.service.d/zz-key-hygiene.conf").read_text()
        self.assertIn("LimitCORE=0", api)
        self.assertNotIn("MemorySwapMax", api.split("[Service]")[1])
        pg = (self.root / "etc/systemd/system/postgresql@.service.d/zz-key-hygiene.conf").read_text()
        self.assertIn("MemorySwapMax=0", pg)
        code, out = run_cli(["hygiene", "undo", "--yes"], host)
        self.assertEqual(code, 0, out)
        self.assertEqual(tree_bytes(self.root), before)
        self.assertIn(["sysctl", "-w", "kernel.core_pattern=core"], runner.calls)
        self.assertIn(["sysctl", "-w", "fs.suid_dumpable=2"], runner.calls)

    def test_swap_blocks_without_memory_and_moves_fstab_and_back(self):
        fstab = ("LABEL=root / ext4 defaults 0 1\n/data2/swapfile none swap sw,nofail 0 0\n"
                 "#/data2/swapfile none swap sw 0 0\n")
        self.write("/etc/fstab", fstab)
        self.write("/data2/swapfile", "x" * 4096, 0o600)
        self.write("/proc/meminfo", "MemTotal: 64000000 kB\nMemAvailable: 9000000 kB\n"
                                    "SwapTotal: 16000000 kB\nSwapFree: 12000000 kB\n")
        runner = FakeRunner([(["swapon", "--show=NAME"], "/data2/swapfile\n/dev/zram0\n", 0)])
        host = self.host(runner)
        code, out = run_cli(["swap", "apply", "--yes"], host)
        self.assertEqual(code, 1)
        self.assertIn("MemAvailable", out)                         # 9 GB < 4 GB used + 8 GB
        self.write("/proc/meminfo", "MemTotal: 64000000 kB\nMemAvailable: 32000000 kB\n"
                                    "SwapTotal: 16000000 kB\nSwapFree: 12000000 kB\n")
        before = tree_bytes(self.root)
        code, out = run_cli(["swap", "apply", "--yes"], host)
        self.assertEqual(code, 0, out)
        new = (self.root / "etc/fstab").read_text()
        self.assertIn("# /data2/swapfile none swap sw,nofail 0 0", new)
        self.assertIn("LABEL=root / ext4 defaults 0 1\n", new)
        order = [c[0] for c in runner.calls]
        self.assertLess(order.index("systemctl"), order.index("swapoff"))   # new swap first
        self.assertFalse([c for c in runner.calls if c[0] == "fallocate"])   # nothing on a volume
        unit = (self.root / "etc/systemd/system/plx-zram-swap.service").read_text()
        self.assertIn("echo zstd > /sys/block/zram0/comp_algorithm && echo 4096 > "
                      f"/sys/block/zram0/disksize && echo {8 * 2**30} > /sys/block/zram0/mem_limit", unit)
        self.assertIn("swapon --priority 100 /dev/zram0", unit)
        code, out = run_cli(["swap", "undo", "--yes"], host)
        self.assertEqual(code, 0, out)
        self.assertEqual(tree_bytes(self.root), before)
        self.assertLess(runner.calls.index(["swapon", "/data2/swapfile"]),
                        runner.calls.index(["systemctl", "disable", "--now", "plx-zram-swap.service"]))

    def test_swap_stops_before_the_old_file_when_zram_does_not_come_up(self):
        self.write("/etc/fstab", "/data2/swapfile none swap sw 0 0\n")
        self.write("/data2/swapfile", "x" * 4096, 0o600)
        self.write("/proc/meminfo", "MemTotal: 64000000 kB\nMemAvailable: 32000000 kB\n"
                                    "SwapTotal: 16000000 kB\nSwapFree: 12000000 kB\n")
        runner = FakeRunner([(["swapon", "--show=NAME"], "/data2/swapfile\n", 0)])
        code, out = run_cli(["swap", "apply", "--yes"], self.host(runner))
        self.assertNotEqual(code, 0)
        self.assertIn("did not come up", out)
        self.assertNotIn("swapoff", [c[0] for c in runner.calls])
        self.assertIn("/data2/swapfile none swap sw 0 0", (self.root / "etc/fstab").read_text())

    def test_swap_refuses_a_zram_device_already_set_up(self):
        self.write("/etc/fstab", "/data2/swapfile none swap sw 0 0\n")
        self.write("/sys/block/zram0/disksize", "4294967296\n")
        self.write("/proc/meminfo", "MemTotal: 64000000 kB\nMemAvailable: 64000000 kB\n")
        code, out = run_cli(["swap", "plan"], self.host(FakeRunner()))
        self.assertEqual(code, 1)
        self.assertIn("already set up", out)

    def test_swap_refuses_an_fstab_it_does_not_understand(self):
        self.write("/etc/fstab", "/data2/swapfile none swap sw 0 0\n/data2/swapfile none swap sw 0 0\n")
        self.write("/proc/meminfo", "MemAvailable: 64000000 kB\n")
        code, out = run_cli(["swap", "plan"], self.host(FakeRunner()))
        self.assertEqual(code, 1)
        self.assertIn("no single active swap line", out)


# ---------------------------------------------------------------------- real Postgres

def _initdb() -> str | None:
    found = [os.environ.get("PLX_DOORS_INITDB") or "", shutil.which("initdb") or ""]
    found += sorted(glob.glob("/usr/lib/postgresql/*/bin/initdb"), reverse=True)
    found += sorted(glob.glob(os.path.expanduser("~/plx-tests/*/bin/initdb")), reverse=True)
    return next((f for f in found if f and os.access(f, os.X_OK)), None)


class Cluster:
    """A throwaway cluster with a conf.d, on a Unix socket only."""

    def __init__(self, base: Path):
        initdb = _initdb()
        self.bin = Path(initdb).parent
        self.data = base / "pg"
        self.sock = base / "sock"
        self.sock.mkdir()
        subprocess.run([initdb, "-D", str(self.data), "-A", "trust", "--no-sync"], check=True,
                       capture_output=True)
        (self.data / "conf.d").mkdir()
        with open(self.data / "postgresql.conf", "a") as conf:
            # the box's settings, then conf.d last (as Debian's postgresql.conf ends)
            conf.write("log_min_duration_statement = 2000\nlog_temp_files = 102400\n"
                       "include_dir = 'conf.d'\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = str(s.getsockname()[1])
        subprocess.run([str(self.bin / "pg_ctl"), "-D", str(self.data), "-w", "-l",
                        str(base / "pg.log"), "-o", f"-k {self.sock} -p {self.port} -c listen_addresses=''",
                        "start"], check=True, capture_output=True)
        self.psql = [str(self.bin / "psql"), "-X", "-At", "-v", "ON_ERROR_STOP=1", "-h",
                     str(self.sock), "-p", self.port, "-d", "postgres"]

    def sql(self, statement: str) -> str:
        return subprocess.run([*self.psql, "-c", statement], check=True, capture_output=True,
                              text=True).stdout.strip()

    def stop(self):
        subprocess.run([str(self.bin / "pg_ctl"), "-D", str(self.data), "-m", "immediate", "stop"],
                       capture_output=True)


class PostgresDoorsTest(HostTree):
    @classmethod
    def setUpClass(cls):
        if _initdb() is None:
            raise unittest.SkipTest("no initdb on this host")
        if not shutil.which("visudo") and not os.path.exists("/usr/sbin/visudo"):
            raise unittest.SkipTest("no visudo on this host (the handover checks each sudoers edit with it)")
        cls.base = Path(tempfile.mkdtemp(prefix="doors-pg-"))
        cls.pg = Cluster(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.pg.stop()
        shutil.rmtree(cls.base, True)

    def link_cluster(self):
        # the tool sees the cluster's conf.d as /pg/conf.d of its host tree (pglog tests only:
        # the handover tests compare the whole tree, which must not reach into the cluster)
        (self.root / "pg").symlink_to(self.pg.data)

    def pg_host(self, runner=None, **kw):
        return self.host(runner or FakeRunner(), psql=self.pg.psql, **kw)

    def settings(self, names):
        rows = self.pg.sql("SELECT name || '=' || setting FROM pg_settings WHERE name IN (" +
                           ", ".join(f"'{n}'" for n in names) + ") ORDER BY 1")
        return dict(line.split("=", 1) for line in rows.splitlines())

    def test_pglog_install_verify_undo_on_a_real_cluster(self):
        self.link_cluster()
        names = list(doors.PgLog().settings())
        host = self.pg_host()
        before = self.settings(names)
        code, out = run_cli(["pglog", "verify", "--conf-d", "/pg/conf.d"], host)
        self.assertEqual(code, 1, out)
        code, out = run_cli(["pglog", "apply", "--yes", "--conf-d", "/pg/conf.d"], host)
        self.assertEqual(code, 0, out)
        time.sleep(0.5)        # pg_reload_conf only signals the postmaster
        code, out = run_cli(["pglog", "verify", "--conf-d", "/pg/conf.d"], host)
        self.assertEqual(code, 0, out)
        after = self.settings(names)
        self.assertEqual((after["log_min_duration_statement"], after["log_min_error_statement"],
                          after["log_error_verbosity"], after["log_parameter_max_length"],
                          after["log_temp_files"]), ("-1", "panic", "terse", "0", "102400"))
        recorded = json.loads((self.root / "etc/plx/doors/pglog-before.json").read_text())
        self.assertEqual(recorded["log_min_duration_statement"], "2000")
        code, out = run_cli(["pglog", "undo", "--yes", "--conf-d", "/pg/conf.d"], host)
        self.assertEqual(code, 0, out)
        time.sleep(0.5)
        self.assertEqual(self.settings(names), before)
        self.assertFalse((self.pg.data / "conf.d" / doors.PG_PRIVACY_CONF.name).exists())

    def test_pglog_an_alter_system_value_is_reset_and_undo_puts_it_back(self):
        # postgresql.auto.conf is read after conf.d: on the box ALTER SYSTEM had set
        # log_min_duration_statement = 2s, which would have kept statement text in the log
        def reset():
            self.pg.sql("ALTER SYSTEM RESET log_min_duration_statement")
            self.pg.sql("SELECT pg_reload_conf()")
        self.addCleanup(reset)
        self.pg.sql("ALTER SYSTEM SET log_min_duration_statement = '2s'")
        self.pg.sql("SELECT pg_reload_conf()")
        self.link_cluster()
        host = self.pg_host()
        code, out = run_cli(["pglog", "apply", "--yes", "--conf-d", "/pg/conf.d"], host)
        self.assertEqual(code, 0, out)
        time.sleep(0.5)
        code, out = run_cli(["pglog", "verify", "--conf-d", "/pg/conf.d"], host)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.settings(["log_min_duration_statement"]),
                         {"log_min_duration_statement": "-1"})
        code, out = run_cli(["pglog", "undo", "--yes", "--conf-d", "/pg/conf.d"], host)
        self.assertEqual(code, 0, out)
        time.sleep(0.5)
        self.assertEqual(self.pg.sql("SELECT setting FROM pg_file_settings WHERE name = "
                                     "'log_min_duration_statement' AND sourcefile LIKE "
                                     "'%postgresql.auto.conf'"), "2s")
        self.assertEqual(self.settings(["log_min_duration_statement"]),
                         {"log_min_duration_statement": "2000"})

    def test_pglog_a_file_the_server_cannot_read_stops_before_the_reload(self):
        bad = self.tmp / "zzz-plx-log-privacy.conf"
        bad.write_text("log_min_duration_statement = -1\nlog_min_error_statement = sometimes\n")
        real, doors.PG_PRIVACY_CONF = doors.PG_PRIVACY_CONF, bad
        self.addCleanup(setattr, doors, "PG_PRIVACY_CONF", real)
        self.link_cluster()
        host = self.pg_host()
        code, out = run_cli(["pglog", "apply", "--yes", "--conf-d", "/pg/conf.d"], host)
        self.assertEqual(code, 1, out)
        self.assertIn("config lines have errors", out)
        self.assertNotIn("pg_reload_conf", (self.tmp / "doors.log").read_text())
        # the broken file is gone at once, so no later reload can pick it up
        self.assertFalse((self.pg.data / "conf.d" / bad.name).exists())
        self.assertEqual(self.settings(["log_min_duration_statement"]),
                         {"log_min_duration_statement": "2000"})

    def test_pglog_a_role_override_is_a_blocker(self):
        self.pg.sql("CREATE ROLE doors_override_r")
        self.addCleanup(self.pg.sql, "DROP ROLE doors_override_r")
        self.pg.sql("ALTER ROLE doors_override_r SET log_min_duration_statement = 0")
        self.link_cluster()
        code, out = run_cli(["pglog", "check", "--conf-d", "/pg/conf.d"], self.pg_host())
        self.assertEqual(code, 1)
        self.assertIn("doors_override_r/*: log_min_duration_statement=0", out)

    # ------------------------------------------------------------------------- handover

    def handover_fixture(self, units="", guard="table inet plx_imds {\n meta skuid { 0, 997 } accept\n}\n"):
        self.pg.sql("CREATE ROLE doors_agent SUPERUSER LOGIN CREATEROLE")
        self.pg.sql("CREATE ROLE doors_full NOLOGIN")
        self.pg.sql("GRANT doors_full TO doors_agent")
        self.pg.sql("GRANT pg_read_all_data TO doors_agent")
        # a path through another role: doors_agent -> doors_mid -> doors_full
        self.pg.sql("CREATE ROLE doors_mid NOLOGIN")
        self.pg.sql("GRANT doors_full TO doors_mid")
        self.pg.sql("GRANT doors_mid TO doors_agent")
        self.pg.sql("CREATE ROLE doors_plain NOLOGIN")
        self.pg.sql("GRANT doors_plain TO doors_agent")
        self.addCleanup(self.pg.sql, "DROP ROLE IF EXISTS doors_plain")
        self.addCleanup(self.pg.sql, "DROP ROLE IF EXISTS doors_mid")
        self.addCleanup(self.pg.sql, "DROP ROLE IF EXISTS doors_agent")
        self.addCleanup(self.pg.sql, "DROP ROLE IF EXISTS doors_full")
        self.write("/etc/sudoers", "Defaults env_reset\nroot ALL=(ALL:ALL) ALL\n%sudo ALL=(ALL:ALL) ALL\n"
                                   "@includedir /etc/sudoers.d\n", 0o440)
        self.write("/etc/sudoers.d/90-cloud-init-users", "# Created by cloud-init\n"
                   "agentx ALL=(ALL) NOPASSWD:ALL\nagentx2 ALL=(ALL) NOPASSWD:ALL\n", 0o440)
        self.write("/etc/sudoers.d/README", "# agentx ALL=(ALL) ALL is only an example here\n", 0o440)
        self.write("/etc/sudoers.d/old.bak", "agentx ALL=(ALL) ALL\n", 0o440)   # a dot: sudo skips it
        self.write("/pg-ident", "# MAP SYSTEM PG\nplxapi plx-workbench plx_api\nplxapi agentx plx_api\n"
                                "plxeval agentx plx_eval   # agents\nplxeval agentx2 plx_eval\n", 0o640)
        self.write("/etc/plx/operator-door.json", '{"enabled": true, "principals": ["claude-code"]}\n')
        home = self.root / "home/agentx/.config/plx"
        home.mkdir(parents=True)
        users = {"agentx": fake_user("agentx", 4242, 4242, "/home/agentx"),
                 "agentx2": fake_user("agentx2", 4243)}
        groups = [grp.struct_group(("sudo", "x", 27, ["agentx", "agentx2"])),
                  grp.struct_group(("docker", "x", 999, ["agentx"])),
                  grp.struct_group(("plx-state", "x", 987, ["agentx"]))]
        runner = FakeRunner([
            (["systemctl", "list-units"], units, 0),
            # one block per unit asked about, so a unit lost between chunks shows in the count
            (["systemctl", "show"], lambda argv: "\n\n".join(
                f"Id={u}\nUser={'agentx' if u.startswith('plx-') else ''}" for u in argv[4:]), 0),
            (["nft", "list", "table"], guard, 0 if guard else 1)])
        host = self.pg_host(runner, passwd=lookup(users),
                            groups=lambda: groups)
        args = ["handover", "--agent-user", "agentx", "--agent-role", "doors_agent", "--full-role",
                "doors_full", "--pg-ident", "/pg-ident"]
        return host, runner, args

    def role(self, name):
        return self.pg.sql(
            "SELECT rolsuper::text || ',' || rolcreaterole::text || ',' || coalesce((SELECT "
            "string_agg(g.rolname, '+' ORDER BY g.rolname) FROM pg_auth_members m JOIN pg_roles g "
            f"ON g.oid = m.roleid WHERE m.member = r.oid), '') FROM pg_roles r WHERE rolname = '{name}'")

    def test_handover_closes_the_agent_paths_and_undo_reopens_them(self):
        host, runner, args = self.handover_fixture()
        before = tree_bytes(self.root)
        code, out = run_cli([args[0], "plan", *args[1:]], host)
        self.assertEqual(code, 0, out)
        self.assertEqual(tree_bytes(self.root), before)
        self.assertEqual(self.role("doors_agent"), "true,true,doors_full+doors_mid+doors_plain+pg_read_all_data")
        code, out = run_cli([args[0], "apply", "--yes", *args[1:]], host)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.role("doors_agent"), "false,false,doors_plain")
        sudoers = (self.root / "etc/sudoers.d/90-cloud-init-users").read_text()
        self.assertNotIn("\nagentx ALL", sudoers)
        self.assertIn("\nagentx2 ALL=(ALL) NOPASSWD:ALL", sudoers)           # another user stays
        ident = (self.root / "pg-ident").read_text()
        self.assertIn("\nplxeval agentx2 plx_eval", ident)
        self.assertNotIn("\nplxapi agentx plx_api", ident)
        self.assertEqual(oct((self.root / "pg-ident").stat().st_mode & 0o777), "0o640")
        self.assertIs(json.loads((self.root / "etc/plx/operator-door.json").read_text())["enabled"], False)
        self.assertIn(["gpasswd", "-d", "agentx", "sudo"], runner.calls)
        self.assertIn(["gpasswd", "-d", "agentx", "docker"], runner.calls)
        self.assertNotIn(["gpasswd", "-d", "agentx", "plx-state"], runner.calls)
        visudo = [c for c in runner.calls if c[0] == "visudo"]
        self.assertTrue(visudo)
        groups_after = [grp.struct_group(("sudo", "x", 27, ["agentx2"]))]
        host.groups = lambda: groups_after
        code, out = run_cli([args[0], "verify", *args[1:]], host)
        self.assertEqual(code, 0, out)
        code, out = run_cli([args[0], "undo", "--yes", *args[1:]], host)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.role("doors_agent"), "true,true,doors_full+doors_mid+doors_plain+pg_read_all_data")
        self.assertEqual(tree_bytes(self.root), before)
        self.assertIn(["gpasswd", "-a", "agentx", "docker"], runner.calls)

    def test_handover_blocks_while_services_or_secrets_or_imds_stay_with_the_agent(self):
        units = "".join(f"plx-u{n}.service loaded active running x\n" for n in range(450))
        host, runner, args = self.handover_fixture(
            units=units + "ssh.service loaded active running y\n",
            guard="table inet plx_imds {\n meta skuid { 0, 997, 4242 } accept\n}\n")
        self.write("/home/agentx/.config/plx/plx.env", "X=1\n", 0o644)    # anyone may read it
        before = tree_bytes(self.root)
        code, out = run_cli([args[0], "apply", "--yes", *args[1:]], host)
        self.assertEqual(code, 1, out)
        self.assertIn("450 services run as agentx", out)            # 3 chunks of systemctl show
        self.assertEqual(sum(c[:2] == ["systemctl", "show"] for c in runner.calls), 3)
        self.assertIn("can read the secrets file", out)
        self.assertIn("allows agentx's uid 4242", out)
        self.assertEqual(tree_bytes(self.root), before)
        self.assertEqual(self.role("doors_agent"), "true,true,doors_full+doors_mid+doors_plain+pg_read_all_data")

    def test_handover_without_the_metadata_guard_is_blocked(self):
        host, runner, args = self.handover_fixture(guard="")
        code, out = run_cli([args[0], "check", *args[1:]], host)
        self.assertEqual(code, 1, out)
        self.assertIn("metadata guard (doors.py imds) is not loaded", out)


class FileEditTest(unittest.TestCase):
    def test_only_the_named_user_lines_go(self):
        text = ("Defaults env_reset\n# agentx ALL=(ALL) ALL\n%agentx ALL=(ALL) ALL\n"
                "agentx ALL=(ALL) NOPASSWD:ALL\n agentx  ALL=(ALL) ALL\nagentx2 ALL=(ALL) ALL\n")
        new, cut = doors.sudoers_without(text, "agentx")
        self.assertEqual(len(cut), 2)
        self.assertIn("%agentx ALL=(ALL) ALL\n", new)
        self.assertIn("agentx2 ALL=(ALL) ALL\n", new)
        ident = "m agentx r\nm agentx2 r\n# m agentx r\nm  agentx  r # c\n"
        new, cut = doors.ident_without(ident, "agentx")
        self.assertEqual(len(cut), 2)
        self.assertIn("m agentx2 r\n", new)

    def test_the_privacy_file_keeps_todays_temp_file_threshold(self):
        conf = doors.conf_settings(doors.PG_PRIVACY_CONF.read_text())
        self.assertEqual(conf["log_temp_files"], "102400")


# --------------------------------------------------------------------------------- aws

def resolve(node, params):
    """Evaluate Fn::If / Ref AWS::NoValue under parameter choices (only what the template uses)."""
    conditions = {"UseVpce": params["NetworkGuard"] == "vpce",
                  "OperatorDoorOpen": params["OperatorDoorOpen"] == "true",
                  "BackupOpenedByApp": params["BackupOpenedBy"] == "app-role",
                  "MakeTrail": params.get("MakeTrail", "true") == "true"}
    none = object()

    def walk(n):
        if isinstance(n, dict):
            if set(n) == {"Fn::If"}:
                cond, yes, no = n["Fn::If"]
                return walk(yes if conditions[cond] else no)
            if n == {"Ref": "AWS::NoValue"}:
                return none
            return {k: v for k, v in ((k, walk(v)) for k, v in n.items()) if v is not none}
        if isinstance(n, list):
            return [v for v in (walk(x) for x in n) if v is not none]
        return n
    return walk(node)


class AwsTemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.gen = _load("plx_doors_aws", DOORS / "aws_template.py")
        except ImportError as error:     # operating.crypto.keys needs `cryptography`
            raise unittest.SkipTest(f"aws_template needs {error.name}") from error
        cls.tpl = json.loads((DOORS / "aws" / "plx-doors.cfn.json").read_text())

    def test_the_committed_template_is_what_the_generator_prints(self):
        self.assertEqual((DOORS / "aws" / "plx-doors.cfn.json").read_text(), self.gen.text())
        self.assertLess(len(self.gen.text()), 51_200)       # CloudFormation's inline limit

    def keys(self, params):
        out = {}
        for name, res in self.tpl["Resources"].items():
            if res["Type"] == "AWS::KMS::Key":
                out[name] = resolve(res["Properties"]["KeyPolicy"]["Statement"], params)
        return out

    def test_one_key_per_class_and_only_named_roles_use_it(self):
        from operating.crypto.classes import DataClass
        params = {"NetworkGuard": "vpce", "OperatorDoorOpen": "true", "BackupOpenedBy": "restore-role"}
        keys = self.keys(params)
        # every class has its key here except Restricted (K2), whose policy is v3's (named),
        # and Confidential (the v4 record door's class, keyed in the v4 Crypto account)
        self.assertEqual(sorted(keys), sorted(f"{c.value.capitalize()}Key" for c in DataClass
                                              if c not in (DataClass.RESTRICTED,
                                                           DataClass.CONFIDENTIAL)))
        self.assertEqual([c for c in DataClass if c not in self.gen.TEMPLATE_CLASSES],
                         [DataClass.RESTRICTED, DataClass.CONFIDENTIAL])
        for name, statements in keys.items():
            admin = [s for s in statements if s["Sid"] == "KeyAdministrationNeverUse"][0]
            self.assertFalse(any(a in ("kms:Decrypt", "kms:Encrypt", "kms:*") or a.startswith(
                ("kms:GenerateDataKey", "kms:ReEncrypt")) for a in admin["Action"]), name)
            deny = [s for s in statements if s["Sid"] == "NobodyElseUsesTheKey"][0]
            self.assertEqual(deny["Effect"], "Deny")
            self.assertIn("kms:Decrypt", deny["Action"])
            allowed = deny["Condition"]["ArnNotEquals"]["aws:PrincipalArn"]
            allowed_roles = sorted(a["Fn::Sub"].rsplit("/", 1)[1] for a in allowed)
            users = sorted({s["Principal"]["AWS"]["Fn::Sub"].rsplit("/", 1)[1] for s in statements
                            if s["Effect"] == "Allow" and s["Sid"] != "KeyAdministrationNeverUse"
                            and "kms:Decrypt" in s["Action"]})
            self.assertEqual(users, allowed_roles, name)
            self.assertTrue(any(s["Sid"] == "NoGrants" and s["Effect"] == "Deny" for s in statements))
            if name == "BackupKey":
                self.assertEqual(users, ["plx-restore"])
            else:
                self.assertEqual(users, ["plx-operator-door", "plx-workbench-app"])
                app = [s for s in statements if s["Sid"] == "AppUsesItsClassFromTheBox"][0]
                cls = name[:-3].lower()
                self.assertEqual(app["Condition"]["StringEquals"]["kms:EncryptionContext:plx:class"], cls)
                self.assertEqual(app["Condition"]["StringEquals"]["aws:SourceVpce"], {"Ref": "KmsVpceId"})

    def test_closing_the_operator_door_removes_it_from_every_policy(self):
        closed = {"NetworkGuard": "sourceip", "OperatorDoorOpen": "false", "BackupOpenedBy": "app-role"}
        text = json.dumps(self.keys(closed))
        self.assertNotIn("plx-operator-door", text)
        self.assertNotIn("plx-restore", text)
        for name, statements in self.keys(closed).items():
            for s in statements:
                if s.get("Sid") == "AppUsesItsClassFromTheBox":
                    self.assertEqual(s["Condition"]["IpAddress"]["aws:SourceIp"], {"Fn::Sub": "${BoxEgressIp}/32"})

    def test_every_alarm_filter_fits_cloudwatch_and_routine_ceilings_have_no_default(self):
        values = {"AWS::Partition": "aws", "AWS::AccountId": "123456789012",
                  "KmsVpceId": "vpce-0123456789abcdef0", "BoxEgressIp": "203.0.113.7"}
        for name, res in self.tpl["Resources"].items():
            if res["Type"] != "AWS::Logs::MetricFilter":
                continue
            for params in ({"NetworkGuard": "vpce"}, {"NetworkGuard": "sourceip"}):
                pattern = resolve(res["Properties"]["FilterPattern"], {
                    **params, "OperatorDoorOpen": "true", "BackupOpenedBy": "restore-role"})
                text = pattern["Fn::Sub"] if isinstance(pattern, dict) else pattern
                for key, value in values.items():
                    text = text.replace("${" + key + "}", value)
                text = __import__("re").sub(r"\$\{\w+Key\.Arn\}", "arn:aws:kms:us-east-1:123456789012:key/"
                                            "0123abcd-0123-4567-89ab-0123456789ab", text)
                self.assertNotIn("${", text, name)
                self.assertLessEqual(len(text), 1024, name)
        ceilings = [p for p in self.tpl["Parameters"] if p.startswith("RoutineDecryptsPer5Min")]
        self.assertEqual(len(ceilings), 3)
        self.assertTrue(all("Default" not in self.tpl["Parameters"][p] for p in ceilings))


if __name__ == "__main__":
    unittest.main()
