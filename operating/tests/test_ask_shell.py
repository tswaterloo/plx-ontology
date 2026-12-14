"""``plx.shell`` (``operating.ask_shell``): the Ask's sandboxed workspace.

At its boundaries: the sandbox (no network, no secret in its environment, nothing of the host
but /usr, the analysis Python and its own /work, nobody, no capability, limits it cannot raise),
the workspace (one per session, never another's), the broker (only plx.sql / plx.search /
plx.open, only its own results, fails closed), the host (plx.shell listed and served only where
the sandbox can be made; reads go through the host's own call as the session) and, on a real
Postgres door, permission parity with plx.sql (a staff reader's finance-marked cell is NULL
from the shell as from plx.sql; no session setting is readable; the standby route is the one
plx.sql takes; every row of a result streams back once).

The sandbox tests need bubblewrap with user namespaces (the Sparks' s7d3d); elsewhere they are
skipped by name (``SANDBOX``), and the host tests prove the tool is then not offered."""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from ontology.core import Actor
from operating import ask_shell

SANDBOX, WHY = ask_shell.available()
NEEDS = unittest.skipUnless(SANDBOX, f"no sandbox on this host: {WHY}")


def _workspace(test: unittest.TestCase, dispatch=None, results=None, base=None
               ) -> ask_shell.Workspace:
    if base is None:
        tmp = tempfile.TemporaryDirectory(prefix="plx-ask-shell-test-")
        test.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
    ws = ask_shell.Workspace(dispatch or (lambda name, args: {"called": name, "args": args}),
                             base=base, results=results, session_seconds=600)
    test.addCleanup(ws.close)
    return ws


def _put(ws: ask_shell.Workspace, name: str, text: str) -> None:
    """Write ``text`` to /work/``name`` from inside the sandbox (its /work is its own tmpfs)."""
    data = base64.b64encode(text.encode("utf-8")).decode("ascii")
    got = ws.run(f"echo {data} | base64 -d > '{name}'")
    assert got["exit_code"] == 0, got


class SeccompTable(unittest.TestCase):
    def test_the_syscall_numbers_are_the_kernels_own(self):
        """Each machine's numbers against its kernel header where it is installed here."""
        import platform
        import re
        headers = {"x86_64": "/usr/include/x86_64-linux-gnu/asm/unistd_64.h",
                   "aarch64": "/usr/include/asm-generic/unistd.h"}
        machine = platform.machine()
        path = headers.get(machine)
        if path is None or not os.path.exists(path):
            self.skipTest(f"no kernel header for {machine} here")
        text = Path(path).read_text(encoding="utf-8")
        for name, number in ask_shell._ARCHES[machine][1].items():
            found = re.search(rf"#define __NR_{name}\s+(\d+)\b", text)
            self.assertIsNotNone(found, name)
            self.assertEqual(int(found.group(1)), number, name)

    def test_an_unknown_machine_has_no_sandbox(self):
        with self.assertRaises(RuntimeError):
            ask_shell.seccomp_program("riscv64")


@NEEDS
class Sandbox(unittest.TestCase):
    def test_no_network_but_the_broker(self):
        # a listener on the host's loopback and one in its abstract socket namespace: neither
        # is reachable, nor anything outside; only lo exists
        tcp = socket.socket()
        tcp.bind(("127.0.0.1", 0))
        tcp.listen(1)
        self.addCleanup(tcp.close)
        abstract = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        abstract.bind("\0plx-ask-shell-test-%d" % os.getpid())
        abstract.listen(1)
        self.addCleanup(abstract.close)
        port = tcp.getsockname()[1]
        probe = (
            "import socket\n"
            "def tcp(h, p):\n"
            "    s = socket.socket(); s.settimeout(3)\n"
            "    try: s.connect((h, p)); return 'OPEN'\n"
            "    except OSError as e: return 'blocked'\n"
            "def unix(name):\n"
            "    s = socket.socket(socket.AF_UNIX); s.settimeout(3)\n"
            "    try: s.connect(name); return 'OPEN'\n"
            "    except OSError as e: return 'blocked'\n"
            f"print(tcp('127.0.0.1', {port}), tcp('1.1.1.1', 443), tcp('169.254.169.254', 80),"
            f" unix('\\0plx-ask-shell-test-{os.getpid()}'))\n")
        ws = _workspace(self)
        _put(ws, "probe.py", probe)
        out = ws.run("python3 probe.py; ls /sys/class/net 2>/dev/null; "
                     "tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' '")
        self.assertEqual(out["exit_code"], 0, out)
        lines = out["stdout"].split()
        self.assertEqual(lines[:4], ["blocked"] * 4, out)
        self.assertEqual(lines[4:], ["lo"], out)

    def test_no_secret_in_the_environment(self):
        planted = {"PLX_PG_DSN": "postgresql://u:pw@h/db", "AWS_SECRET_ACCESS_KEY": "k",
                   "PLX_AGENT_SESSION_TICKET": "t", "PLX_COMMS_KEYS": "writer",
                   "PLX_WORKBENCH_API_KEY": "a", "ANTHROPIC_API_KEY": "x"}
        with mock.patch.dict(os.environ, planted):
            out = _workspace(self).run("env -0")
        names = {item.split("=", 1)[0] for item in out["stdout"].split("\0") if item}
        names.discard("_")
        self.assertEqual(names, {"HOME", "PATH", "LANG", "TMPDIR", "PYTHONPATH",
                                 "PYTHONDONTWRITEBYTECODE", "MPLBACKEND", "PLX_BROKER", "USER",
                                 "PLX_SHOWN_BYTES", "PLX_OUT_BYTES", "PWD", "SHLVL"}, out)
        for value in planted.values():
            self.assertNotIn("=" + value + "\0", out["stdout"])

    def test_nothing_of_the_host_but_usr_python_and_its_own_work(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (Path(outside.name) / "secret").write_text("s", encoding="utf-8")
        ws = _workspace(self)
        hidden = [outside.name, str(ws.root), "/etc/plx", "/data/plx-state", "/var", "/root",
                  os.path.expanduser("~/.config/plx"), os.path.expanduser("~/.aws"),
                  str(Path(__file__).resolve().parents[2]), "/run", "/var/run/postgresql",
                  "/etc/shadow", "/etc/ssh", "/sys"]
        checks = "; ".join(f"test -e '{p}' && echo SEEN:{p}" for p in hidden)
        out = ws.run(
            f"{checks}; id -u; id -g; grep CapEff /proc/self/status; "
            "touch /usr/x 2>/dev/null && echo USR_WRITABLE; "
            "touch /opt/plx/x 2>/dev/null && echo CLIENT_WRITABLE; "
            "touch /plx/x 2>/dev/null && echo PLX_WRITABLE; "
            "echo ok > /work/f && cat /work/f; ls /proc | grep -c '^[0-9]'; "
            "find /home /data -mindepth 1 -maxdepth 4 2>/dev/null | sed 's/^/PATH:/'")
        said = out["stdout"].split()
        self.assertFalse([s for s in said if s.startswith("SEEN:")], out)
        self.assertNotIn("USR_WRITABLE", said)
        self.assertNotIn("CLIENT_WRITABLE", said)
        self.assertNotIn("PLX_WRITABLE", said)
        self.assertEqual(said[:2], ["65534", "65534"], out)
        self.assertIn("CapEff:\t0000000000000000", out["stdout"])
        self.assertIn("ok", said)
        # its own PID namespace: a handful of its own processes, none of the host's
        paths = [s[5:] for s in said if s.startswith("PATH:")]
        self.assertLess(int([s for s in said if not s.startswith("PATH:")][-1]), 10, out)
        # under /home and /data: only the analysis venv's own path (bound read-only), if any
        prefix = ask_shell.analysis_prefix()
        for path in paths:
            self.assertTrue(prefix and (prefix == path or prefix.startswith(path + "/")
                                        or path.startswith(prefix + "/")), (path, prefix))

    def test_limits_are_set_inside_and_cannot_be_raised(self):
        # the host user runs more processes than the sandbox's limit: they never count
        # against it (the count is the sandbox's own user namespace's)
        sleepers = [subprocess.Popen(["sleep", "30"]) for _ in range(45)]
        for p in sleepers:
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
        uid = os.getuid()
        host_tasks = sum(len(os.listdir(f"/proc/{p}/task")) for p in os.listdir("/proc")
                         if p.isdigit() and _uid_of(p) == uid)
        self.assertGreater(host_tasks, 40)
        with mock.patch.dict(os.environ, {ask_shell.PROCESSES_ENV: "40"}):
            out = _workspace(self).run(
                "ulimit -u; ulimit -Hu; ulimit -f; "
                "prlimit --nproc=100000:100000 --pid $$ 2>/dev/null || echo CANNOT_RAISE; "
                "for i in $(seq 20); do sleep 1 & done; wait; echo STARTED_20; "
                "for i in $(seq 80); do sleep 2 & done 2>/dev/null; echo forked")
        said = out["stdout"].split()
        self.assertEqual(said[:2], ["40", "40"], out)
        self.assertEqual(int(said[2]) * 1024, max(ask_shell.work_bytes(), ask_shell.tmp_bytes()))
        self.assertIn("CANNOT_RAISE", said)
        self.assertIn("STARTED_20", said)

    def test_a_disk_filling_command_is_stopped_at_the_cap(self):
        cap = 20 << 20
        with mock.patch.dict(os.environ, {ask_shell.WORK_ENV: str(cap),
                                          ask_shell.TMP_ENV: str(cap)}):
            ws = _workspace(self)
            # stopped by the tmpfs (ENOSPC) or the file-size limit (SIGXFSZ): never 0
            out = ws.run("for f in /work/big /tmp/big; do (dd if=/dev/zero of=$f bs=1M "
                         "count=200 2>/dev/null); [ $? -ne 0 ] && echo 1 || echo 0; done; "
                         "stat -c %s /work/big /tmp/big; df -B1 --output=size /work /tmp "
                         "| tail -2")
            said = [int(x) for x in out["stdout"].split()]
            self.assertEqual(said[:2], [1, 1], out)            # each write was stopped
            self.assertTrue(all(s <= cap for s in said[2:4]), out)
            self.assertEqual(said[4:], [cap, cap], out)        # the tmpfs are that size
            # the workspace goes on: room made, the next command writes again
            again = ws.run("rm /work/big; echo fine > /work/f; cat /work/f")
            self.assertEqual(again["stdout"], "fine\n", again)
            # nothing of it reached the host's disk: the host directory holds only its files
            host = sum(p.stat().st_size for p in ws.root.rglob("*") if p.is_file())
            self.assertLess(host, 64 << 10)

    def test_a_commands_kept_output_stops_at_its_cap_said(self):
        with mock.patch.dict(os.environ, {ask_shell.OUT_ENV: str(1 << 20)}):
            ws = _workspace(self)
            with mock.patch.object(ask_shell, "SHOWN_CHARS", 1000):
                out = ws.run("seq 1 1000000")
        total = len("".join(f"{i}\n" for i in range(1, 1000001)))
        kept = out["stdout_kept"]
        self.assertEqual((kept["bytes"], kept["kept_bytes"]), (total, 1 << 20), out)
        self.assertIn(f"the first {1 << 20} bytes are kept", kept["note"])
        size = ws.run(f"stat -c %s {kept['file']}")
        self.assertEqual(int(size["stdout"]), 1 << 20)

    def test_the_seccomp_filter_refuses_namespaces_io_uring_and_bpf(self):
        probe = (
            "import ctypes, os, platform, threading, subprocess\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "nr = {'x86_64': {'io_uring_setup': 425, 'bpf': 321, 'unshare': 272, 'clone': 56},\n"
            "      'aarch64': {'io_uring_setup': 425, 'bpf': 280, 'unshare': 97, 'clone': 220}}"
            "[platform.machine()]\n"
            "def call(n, *a):\n"
            "    r = libc.syscall(n, *a); return 'ok' if r >= 0 else os.strerror(ctypes.get_errno())\n"
            "print('io_uring', call(nr['io_uring_setup'], 8, ctypes.c_void_p(0)))\n"
            "print('bpf', call(nr['bpf'], 0, ctypes.c_void_p(0), 0))\n"
            "print('unshare', call(nr['unshare'], 0x10000000))\n"
            "print('unshare_net', call(nr['unshare'], 0x40000000))\n"
            "print('clone_newuser', call(nr['clone'], 0x10000000 | 17, 0, 0, 0, 0))\n"
            "t = threading.Thread(target=lambda: None); t.start(); t.join(); print('thread ok')\n"
            "print('spawn', subprocess.run(['true']).returncode)\n")
        ws = _workspace(self)
        _put(ws, "sc.py", probe)
        out = ws.run("python3 sc.py; unshare -U true 2>/dev/null || echo UNSHARE_REFUSED")
        lines = dict(line.split(" ", 1) for line in out["stdout"].splitlines() if " " in line)
        for name in ("io_uring", "bpf", "unshare", "unshare_net", "clone_newuser"):
            self.assertEqual(lines[name], "Operation not permitted", out)
        self.assertEqual(lines["thread"], "ok")
        self.assertEqual(lines["spawn"], "0")
        self.assertIn("UNSHARE_REFUSED", out["stdout"])

    def test_scratch_is_its_own_session_only(self):
        one, two = _workspace(self), _workspace(self)
        one.run("echo mine > /work/a.txt")
        self.assertEqual(one.run("cat /work/a.txt")["stdout"], "mine\n")   # files carry over
        seen = two.run("ls /work; cat /work/a.txt 2>/dev/null")
        self.assertEqual(seen["stdout"], "", seen)
        pid, root = one.pid, one.root
        one.close()
        self.assertFalse(root.exists())
        self.assertFalse(os.path.exists(f"/proc/{pid}"))   # its sandbox ended with it

    def test_a_commands_processes_end_with_it(self):
        ws = _workspace(self)
        ws.run("sleep 300 & sleep 301 & echo started")
        left = ws.run("ps -eo args | grep -c '^sleep 30' || true")
        self.assertEqual(left["stdout"].strip(), "0", left)

    def test_a_workspace_a_killed_host_left_is_swept(self):
        tmp = tempfile.TemporaryDirectory(prefix="plx-ask-shell-sweep-")
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        dead = subprocess.Popen(["true"])
        dead.wait()
        stale = base / f"{ask_shell.PREFIX}dead-1"
        stale.mkdir()
        (stale / "owner").write_text(f"{dead.pid} 1", encoding="utf-8")
        live = _workspace(self, base=base)
        again = _workspace(self, base=base)   # sweeps; the live one is kept
        self.assertFalse(stale.exists())
        self.assertTrue(live.root.exists() and again.root.exists())

    def test_output_past_the_reply_is_kept_whole(self):
        ws = _workspace(self)
        with mock.patch.object(ask_shell, "SHOWN_CHARS", 1000):
            out = ws.run("seq 1 100000")
        kept = out["stdout_kept"]
        self.assertEqual(len(out["stdout"]), 1000)
        self.assertEqual(kept["bytes"], len("".join(f"{i}\n" for i in range(1, 100001))))
        again = ws.run(f"wc -c < {kept['file']}; tail -1 {kept['file']}")
        self.assertEqual(again["stdout"].split(), [str(kept["bytes"]), "100000"])

    def test_the_broker_answers_only_its_own_tools_and_results(self):
        calls = []

        def dispatch(name, args):
            calls.append(name)
            return {"hits": [], "said": args}
        ws = _workspace(self, dispatch)
        script = (
            "import json, socket\n"
            "def ask(r):\n"
            "    s = socket.socket(socket.AF_UNIX); s.connect('/plx/broker.sock')\n"
            "    s.sendall((json.dumps(r) + '\\n').encode()); return json.loads(s.makefile().readline())\n"
            "for r in [{'op': 'call', 'tool': 'plx.prepare_write', 'args': {}},\n"
            "          {'op': 'call', 'tool': 'plx.shell', 'args': {'command': 'x'}},\n"
            "          {'op': 'exec', 'args': {}}, {'op': 'rows', 'result': 'sql://' + '0' * 20, 'offset': 0},\n"
            "          {'op': 'call', 'tool': 'plx.search', 'args': {'query': 'w'}}]:\n"
            "    got = ask(r); print(got['ok'], got.get('error'))\n")
        _put(ws, "b.py", script)
        out = ws.run("python3 b.py; plx-search some words")
        lines = out["stdout"].splitlines()
        self.assertEqual(lines[:5], ["False unknown_tool", "False unknown_tool",
                                     "False unknown_op", "False not_yours", "True None"], out)
        self.assertEqual(json.loads("\n".join(lines[5:])), {"hits": [],
                                                            "said": {"query": "some words"}})
        self.assertEqual(calls, ["plx.search", "plx.search"])


def _uid_of(pid: str) -> int:
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return -1


class Host(unittest.TestCase):
    """The Ask's host lists and serves plx.shell only where the sandbox can be made; a
    command's reads are the host's own calls as the session's person."""

    def _server(self, test):
        from operating.mcp_server import MCPServer
        from operating.tests import test_mcp_case_tools as cases
        test_case = cases.CaseToolsTestCase("run")
        test_case.setUp()
        self.addCleanup(test_case.doCleanups)
        server = MCPServer(case_runtime=test_case.runtime(),
                           actor=Actor("plx", cases.OPS), test_capabilities=True,
                           agent="plx.agent.ask")
        server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                  "clientInfo": {"name": "t", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return server

    def test_not_offered_where_the_sandbox_cannot_be_made(self):
        with mock.patch.object(ask_shell, "available", return_value=(False, "no bwrap")):
            server = self._server(self)
        listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertNotIn("plx.shell", {t["name"] for t in listed["result"]["tools"]})
        called = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                "params": {"name": "plx.shell",
                                           "arguments": {"command": "id"}}})
        self.assertEqual(called["error"]["message"], "Unknown tool")

    def test_the_prompt_says_the_shell_only_where_it_is_offered(self):
        from operator_api import simple_ask
        for ok in (True, False):
            with mock.patch.object(ask_shell, "available", return_value=(ok, "")), \
                    mock.patch("operating.ontology_tools_sql._dictionary", return_value={}), \
                    mock.patch("operating.ontology_tools_sql.served_views", return_value=None), \
                    mock.patch("operating.ontology_tools_sql.reach") as reach:
                reach.return_value.schemas = ()
                said = simple_ask.system_prompt()
            self.assertEqual(simple_ask.SHELL_LINE in said, ok)

    @NEEDS
    def test_a_command_reads_through_the_hosts_own_call_as_its_session(self):
        server = self._server(self)
        listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertIn("plx.shell", {t["name"] for t in listed["result"]["tools"]})
        seen = []
        real = type(server)._call

        def _call(this, name, arguments):
            if name == "plx.shell":
                return real(this, name, arguments)
            seen.append((this is server, name, dict(arguments)))
            return {"hits": [{"handle": "mail://x"}]}
        with mock.patch.object(type(server), "_call", _call):
            got = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                 "params": {"name": "plx.shell", "arguments": {
                                     "command": "plx-search quarterly freight; echo done"}}})
        result = got["result"]
        self.assertFalse(result["isError"], result)
        self.assertEqual(seen, [(True, "plx.search", {"query": "quarterly freight"})])
        text = result["content"][0]["text"]
        self.assertIn("mail://x", text)
        # the command's output leaves as data (an untrusted_text envelope), never bare
        self.assertIn("untrusted_text", text)
        bad = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                             "params": {"name": "plx.shell",
                                        "arguments": {"command": "id", "cwd": "/"}}})
        self.assertTrue(bad["result"]["isError"])

    @NEEDS
    def test_a_file_the_command_renders_reaches_the_model_as_images(self):
        # a sheet 60 columns wide is drawn whole (every column) and shown in parts, as
        # image content after the text; a picture outside /work and an HTML page are said,
        # never shown or silently dropped
        server = self._server(self)
        server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        row = ",".join(f"column {c} value" for c in range(60))
        got = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "plx.shell", "arguments": {"command": (
                                 f"printf '{row}\\n{row}\\n' > wide.csv && plx-look wide.csv"
                                 " && plx-show /etc/passwd; echo '<p>x</p>' > p.html; "
                                 "plx-look p.html")}}})
        result = got["result"]
        self.assertFalse(result["isError"], result)
        text, images = result["content"][0], result["content"][1:]
        self.assertEqual(text["type"], "text")
        body = text["text"]
        self.assertGreater(len(images), 1, body)   # one wide page, in parts
        self.assertTrue(all(b["type"] == "image" and b["mimeType"] in (
            "image/png", "image/jpeg") for b in images))
        for b in images:
            self.assertNotIn(b["data"][:200], body)   # never in the text
        self.assertIn('"rows_by_columns"', body)
        self.assertIn("only a picture in /work is shown", body)
        self.assertIn("plx.build_file", body)            # the HTML page: where to see it

    @NEEDS
    def test_the_notebook_from_the_shell_is_the_sessions_own_tool(self):
        from operating import local_channel
        from operating.agent_session import LocalTool
        asked = []

        def notes(args, seen):
            asked.append((dict(args), [e.get("result", {}).get("result") for e in seen]))
            return {"ok": True, "notes": [], "count": 0}
        channel = local_channel.LocalChannel.for_session(
            {"plx.notes": LocalTool(spec={"name": "plx.notes"}, call=notes,
                                    sees_results=True)}, list)
        self.addCleanup(channel.close)
        server = self._server(self)
        server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        # the gate's notice of its channel, as serve_gate sends it once the client has the list
        self.assertIsNone(server.handle(channel.notice()))
        got = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "plx.shell", "arguments": {
                                 "command": "plx-notes read freight"}}})
        result = got["result"]
        self.assertFalse(result["isError"], result)
        self.assertEqual(asked, [({"action": "read", "query": "freight"}, [])])


@NEEDS
class Parity(unittest.TestCase):
    """On a real Postgres door (``test_operations_views``' store): the shell reads exactly
    what plx.sql reads for the same person."""

    @classmethod
    def setUpClass(cls):
        from operating.tests import test_operations_views as tov
        cls.tov = tov
        tov.OperationsViews.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        cls.tov.OperationsViews.tearDownClass.__func__(cls)

    def setUp(self):
        from operating import ontology_tools_sql as sqlt
        self.sqlt = sqlt
        sqlt._DOOR.clear()
        sqlt._GRANTS.clear()

    def _ws(self, actor):
        from operating.tests import test_business_views as tbv
        tool = self.sqlt.SqlTool(tbv.BusinessViews.base(self))
        return _workspace(self, lambda name, args: tool.call(name, args, actor)), tool

    STATEMENT = ("SELECT project_number, target_price, moq FROM projects "
                 "WHERE project_number = 'PD-26-2026'")

    def test_a_staff_reader_cannot_read_a_finance_marked_cell_from_the_shell(self):
        tov = self.tov
        ws, tool = self._ws(tov.OPS)
        direct = tool.call("plx.sql", {"sql": self.STATEMENT}, tov.OPS)
        _put(ws, "q.py",
             "import json, sys, plx\n"
             "r = plx.sql(sys.argv[1])\n"
             "rows = r.to_dict('records') if hasattr(r, 'to_dict') else list(r)\n"
             "print(json.dumps([[str(v) for v in x.values()] for x in rows]))\n"
             "print(json.dumps(r.attrs['withheld']))\n")
        out = ws.run(f'psql --csv -c "{self.STATEMENT}"; python3 q.py "{self.STATEMENT}"')
        self.assertEqual(out["exit_code"], 0, out)
        lines = out["stdout"].splitlines()
        self.assertEqual(lines[0], "project_number,target_price,moq", out)
        number, price, moq = lines[1].split(",")
        self.assertEqual((number, price, Decimal(moq)), ("PD-26-2026", "", Decimal("10000")),
                         out)
        ((number, price, moq),) = json.loads(lines[2])
        self.assertEqual((number, price, Decimal(moq)), ("PD-26-2026", "None", Decimal("10000")))
        withheld = lines[3]
        # named withheld, as plx.sql names it
        self.assertEqual(json.loads(withheld), direct.get("withheld"))
        self.assertTrue(direct.get("withheld"))
        self.assertIn("withheld from this person", out["stderr"])
        # the finance reader reads it: the same statement, the same path
        ws_f, _ = self._ws(tov.FULL)
        full = ws_f.run(f'python3 -c "import plx; r = plx.sql(\\\"{self.STATEMENT}\\\"); '
                        f"rows = r.to_dict('records') if hasattr(r, 'to_dict') else r; "
                        f"print(repr(rows[0]['target_price']))\"")
        self.assertEqual(full["stdout"].strip(), repr(Decimal("7.80")), full)

    def test_no_session_setting_or_catalog_is_readable_from_the_shell(self):
        ws, _ = self._ws(self.tov.FULL)
        for i, statement in enumerate((
                "SELECT current_setting('plx_aead.reader')",
                "SELECT set_config('role', 'postgres', true)",
                "SELECT name, setting FROM pg_settings",
                "SELECT 1; SET ROLE postgres",
                "RESET ROLE")):
            # the text as one plx.sql statement, exactly as written
            _put(ws, f"s{i}.json", json.dumps({"sql": statement}))
            out = ws.run(f'plx-sql --args "$(cat s{i}.json)"')
            self.assertNotEqual(out["exit_code"], 0, (statement, out))
            self.assertIn("ERROR", out["stderr"], (statement, out))
            self.assertEqual(out["stdout"].strip(), "", (statement, out))

    def test_reads_take_plx_sqls_standby_route(self):
        from operating import standby_route
        ws, _ = self._ws(self.tov.FULL)
        with mock.patch.object(standby_route, "route", return_value=(self.dsn, None)):
            out = ws.run(f'psql -t -A -c "{self.STATEMENT}"')
        self.assertEqual(out["reads"][0]["read_from"], "standby", out)
        self.assertIn("read from the standby", out["stderr"])
        with mock.patch.object(standby_route, "route",
                               return_value=(self.dsn, "the standby is behind")):
            out = ws.run(f'psql -t -A -c "{self.STATEMENT}"')
        self.assertEqual(out["reads"][0]["read_from"], "primary", out)
        self.assertIn("primary because the standby is behind", out["stderr"])

    def test_every_row_streams_back_once(self):
        # N=1, 10 and every movement (60): replies smaller than the result, nothing lost or
        # doubled
        ws, tool = self._ws(self.tov.FULL)
        for n in (1, 10, self.tov.N_MOVES):
            statement = (f"SELECT handle FROM stock_movements ORDER BY handle LIMIT {n}")
            direct = tool.call("plx.sql", {"sql": statement}, self.tov.FULL)
            want = [list(r) for r in self.sqlt.RESULTS.get(
                direct["result"].split("//", 1)[-1])["rows"]]
            with mock.patch.object(ask_shell, "ROWS_PER_REPLY", 7):
                out = ws.run(f'psql -t -A -c "{statement}"')
            got = out["stdout"].split()
            self.assertEqual(len(got), n, out)
            self.assertEqual(got, [r[0] for r in want])
            self.assertEqual(len(set(got)), n)

    def test_parallel_statements_from_one_command_each_get_their_own_rows(self):
        ws, _ = self._ws(self.tov.FULL)
        out = ws.run(
            "for n in 1 2 3 4 5 6 7 8 9 10; do "
            "(psql -t -A -c \"SELECT handle FROM stock_movements ORDER BY handle LIMIT $n\" "
            "> out.$n) & done; wait; for n in 1 2 3 4 5 6 7 8 9 10; do wc -l < out.$n; done")
        self.assertEqual([int(x) for x in out["stdout"].split()], list(range(1, 11)), out)
        self.assertEqual(len(out["reads"]), 10)


class GiveFiles(unittest.TestCase):
    """A file the Ask makes in its workspace reaches the person only by ``plx-give``: read
    out of the sandbox, kept for the session's person by the app (``file_build.give``, the
    same keeping as plx.build_file) and listed in the answer's documents; a file not kept is
    said, never listed; the model never sees or calls the workspace's own give tool."""

    _server = Host._server

    def _given(self, host):
        from operating import local_channel
        from operating.agent_session import LocalTool
        from operator_api import file_build
        from operator_api.tests.test_file_build import Reader
        channel = local_channel.LocalChannel.for_session(
            {local_channel.GIVE_TOOL: LocalTool(
                spec=file_build.GIVE_SPEC, call=lambda a: file_build.give(host, Reader(), a),
                shell_only=True)}, list)
        self.addCleanup(channel.close)
        return channel

    @staticmethod
    def _shell(server, ident, command):
        got = server.handle({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                             "params": {"name": "plx.shell", "arguments": {
                                 "command": command}}})
        return got["result"]

    @NEEDS
    def test_a_workbook_made_in_the_workspace_reaches_the_answer_whole(self):
        import io
        import openpyxl
        from operator_api import assistant_tools
        from operator_api.tests.test_file_build import Host as AppHost
        app = AppHost()
        server = self._server(self)
        server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertIsNone(server.handle(self._given(app).notice()))
        root = server._shell().root
        made = {}
        for n in (1, 10, 60):   # rows of a sheet: none lost, none doubled
            make = ("import openpyxl\n"
                    "wb = openpyxl.Workbook(); ws = wb.active; ws.title = 'Batches'\n"
                    "ws.append(['batch', 'kg'])\n"
                    f"for i in range({n}): ws.append([f'B-{{i:03d}}', i * 2.5])\n"
                    f"wb.save('/work/book{n}.xlsx')\n")
            result = self._shell(server, 10 + n, (
                f"python3 - <<'EOF'\n{make}EOF\n"
                f"printf 'a,b\\n1,2\\n' > notes{n}.csv && plx-give book{n}.xlsx notes{n}.csv"))
            self.assertFalse(result["isError"], result)
            event = {"type": "tool_call", "name": "plx.shell",
                     "result": result["content"][0]["text"]}
            docs = assistant_tools.documents([event])
            self.assertEqual([(d["name"], d["kind"]) for d in docs],
                             [(f"book{n}.xlsx", "xlsx"), (f"notes{n}.csv", "csv")], result)
            self.assertTrue(all(d["download_url"].startswith("/api/instruct/files/f_")
                                and d["size"] > 0 for d in docs))
            self.assertNotIn("not_kept", json.loads(event["result"]))
            made[n] = docs
        # kept for the session's person only, the bytes the sandbox wrote
        books = [k for k in app.up.kept if k[2] == "xlsx"]
        self.assertEqual([(k[0], k[1]) for k in books],
                         [("ana", f"book{n}.xlsx") for n in (1, 10, 60)])
        for (_key, _name, _kind, data), n in zip(books, (1, 10, 60)):
            rows = list(openpyxl.load_workbook(io.BytesIO(data)).active.values)
            self.assertEqual(rows, [("batch", "kg")]
                             + [(f"B-{i:03d}", i * 2.5) for i in range(n)])
        # nothing read out of the sandbox stays on the host
        self.assertEqual([p.name for p in root.iterdir() if p.name.startswith("give-")], [])

    @NEEDS
    def test_a_file_not_kept_is_said_and_never_in_the_answer(self):
        from operator_api import assistant_tools, file_build
        from operator_api.tests.test_file_build import Host as AppHost, Reader
        server = self._server(self)
        server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        # outside /work, or the workspace's own folder: refused in the sandbox, nothing given
        for i, path in enumerate(("/etc/passwd", "/work/.plx/out/1.stdout", "nothing.csv")):
            result = self._shell(server, 3 + i, f"plx-give {path}")
            body = json.loads(result["content"][0]["text"])
            self.assertNotEqual(body["exit_code"], 0, body)
            self.assertNotIn("kept", body)
            self.assertIn("nothing was given", json.dumps(body))
        # no app session to give to (no channel): said, with the way that does reach them
        result = self._shell(server, 9, "printf 'a\\n' > a.csv && plx-give a.csv")
        text = result["content"][0]["text"]
        body = json.loads(text)
        self.assertEqual(body["kept"], [])
        self.assertIn("plx.build_file", json.dumps(body["not_kept"]))
        self.assertEqual(assistant_tools.documents(
            [{"type": "tool_call", "name": "plx.shell", "result": text}]), [])
        # the app's give tool itself keeps only a private file its host read out
        app = AppHost()
        got = file_build.give(app, Reader(), {"files": [{"name": "p", "path": "/etc/passwd"}]})
        self.assertEqual((got["kept"], app.up.kept), ([], []))
        self.assertIn("not a private file", got["not_kept"])
        got = file_build.give(app, Reader(), {"files": "x", "extra": 1})
        self.assertEqual((got["kept"], app.up.kept), ([], []))

    def test_the_model_never_sees_or_calls_the_workspace_give(self):
        import io
        import sys
        import textwrap
        import threading
        from operating import agent_session, local_channel
        from operating.agent_session import LocalTool
        called = []
        with tempfile.TemporaryDirectory() as tmp:
            seen = Path(tmp) / "seen.jsonl"
            host = Path(tmp) / "host.py"
            host.write_text(textwrap.dedent(f"""
                import json, sys
                for line in sys.stdin:
                    m = json.loads(line)
                    open({str(seen)!r}, "a").write(line)
                    if "id" not in m:
                        continue
                    r = {{"tools": [{{"name": "plx.shell"}}]}} if m["method"] == "tools/list" \\
                        else {{"content": [{{"type": "text", "text": "{{}}"}}], "isError": False}}
                    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": m["id"],
                                                 "result": r}}) + "\\n")
                    sys.stdout.flush()
            """), encoding="utf-8")
            give = LocalTool(spec={"name": local_channel.GIVE_TOOL},
                             call=lambda a: called.append(a) or {"kept": []}, shell_only=True)
            answered = {1: threading.Event(), 2: threading.Event()}

            class Out(io.StringIO):
                def write(self, text):
                    n = super().write(text)
                    for line in text.splitlines():
                        ident = json.loads(line).get("id")
                        if ident in answered:
                            answered[ident].set()
                    return n

            def lines():
                # one request at a time, each after the last was answered (as a client)
                yield json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                                  "params": {}}) + "\n"
                answered[1].wait(10)
                yield json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                  "params": {"name": local_channel.GIVE_TOOL, "arguments": {
                                      "files": [{"name": "x", "path": "/etc/passwd"}]}}}) + "\n"
                answered[2].wait(10)
            out = Out()
            agent_session.serve_gate(["plx.shell", local_channel.GIVE_TOOL],
                                     [sys.executable, str(host)], Path(tmp) / "refused.jsonl",
                                     stdin=lines(), stdout=out,
                                     local={local_channel.GIVE_TOOL: give})
            got = {m["id"]: m["result"] for m in map(json.loads, out.getvalue().splitlines())}
            to_host = seen.read_text()
        self.assertEqual([t["name"] for t in got[1]["tools"]], ["plx.shell"])
        self.assertTrue(got[2]["isError"])
        self.assertEqual(json.loads(got[2]["content"][0]["text"])["error"],
                         agent_session.GATE_REFUSAL)
        self.assertEqual(called, [])
        # the session's host is told the channel that reaches it (its workspace only)
        notice = [json.loads(x) for x in to_host.splitlines()
                  if json.loads(x).get("method") == "plx/local_tools"]
        self.assertEqual([n["params"]["tools"] for n in notice], [[local_channel.GIVE_TOOL]])


if __name__ == "__main__":
    unittest.main()
