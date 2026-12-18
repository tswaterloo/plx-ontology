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
            "touch /opt/plx-skills/x 2>/dev/null && echo SKILLS_WRITABLE; "
            "sed -n 2p /opt/plx-skills/xlsx/SKILL.md | sed 's/^/SKILL:/'; "
            "touch /plx/x 2>/dev/null && echo PLX_WRITABLE; "
            "echo ok > /work/f && cat /work/f; ls /proc | grep -c '^[0-9]'; "
            "find /home /data -mindepth 1 -maxdepth 4 2>/dev/null | sed 's/^/PATH:/'")
        said = out["stdout"].split()
        self.assertFalse([s for s in said if s.startswith("SEEN:")], out)
        self.assertNotIn("USR_WRITABLE", said)
        self.assertNotIn("CLIENT_WRITABLE", said)
        # the file skills are read where the model works, never changed there
        self.assertNotIn("SKILLS_WRITABLE", said)
        self.assertIn("SKILL:name:", said)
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
        # the HTML page: the app runs it, and this workspace has no app session: said
        self.assertIn('"not_looked"', body)
        self.assertIn("pages can't be run from this workspace", body)
        self.assertNotIn('"kept"', body)                  # a look gives nothing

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
        from operator_api.tests.test_file_build import READ_DESIGN, Reader
        channel = local_channel.LocalChannel.for_session(
            {local_channel.GIVE_TOOL: LocalTool(
                spec=file_build.GIVE_SPEC,
                call=lambda a, seen=(): file_build.give(host, Reader(), a, seen),
                shell_only=True, sees_results=True)}, lambda: [READ_DESIGN])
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
        # a page is run and used as the person will see it: looked at (shown, never kept),
        # then given; what it reports going wrong reaches the model both times
        from operator_api import file_build
        if file_build._chromium() is not None:
            before = len(app.up.kept)
            result = self._shell(server, 89, (
                "printf '<html><head></head><body><p>x</p><script>missingThing()</script>"
                "</body></html>' > p.html && plx-look p.html"))
            body = json.loads(result["content"][0]["text"])
            self.assertEqual(len(app.up.kept), before)        # looked at, never kept
            self.assertNotIn("kept", body)
            self.assertIn("missingThing", json.dumps(body["looked"][0]["page_errors"]))
            self.assertEqual(body["looked"][0]["images"], len(result["content"]) - 1)
            self.assertGreaterEqual(body["looked"][0]["images"], 1)
            result = self._shell(server, 90, "plx-give p.html")
            event = {"type": "tool_call", "name": "plx.shell",
                     "result": result["content"][0]["text"]}
            self.assertEqual([d["name"] for d in assistant_tools.documents([event])],
                             ["p.html"], result)
            body = json.loads(event["result"])
            self.assertIn("missingThing", json.dumps(body["page_errors"]["p.html"]))
        # nothing read out of the sandbox stays on the host
        self.assertEqual([p.name for p in root.iterdir() if p.name.startswith("give-")], [])

    @NEEDS
    def test_a_file_given_again_or_edited_from_a_copy_is_its_next_version(self):
        # 12-15: a page fixed after a script error was kept as a second file ("ignore the
        # other file"); the same path given again, the edited copy of a file plx-file
        # fetched, or a file named --version-of is that file's next version
        from unittest import mock
        from operating import local_channel
        from operating.agent_session import LocalTool
        from operator_api import assistant_tools, doc_layout, file_build
        from operator_api.tests.test_file_build import Host as AppHost, Reader
        old = "file:f_" + "a" * 24

        def door(backend, reader, handle, text=True):
            if reader.key != "ana" or handle not in (old, "file:f_" + "1".zfill(24)):
                raise doc_layout.Unopened({"error": {"code": "not_found", "message": "not one of yours"}})
            return "earlier rows.csv", b"total: 12\n"
        app = AppHost()
        channel = local_channel.LocalChannel.for_session({
            local_channel.GIVE_TOOL: LocalTool(spec=file_build.GIVE_SPEC, shell_only=True,
                                               call=lambda a: file_build.give(app, Reader(), a)),
            local_channel.FILE_TOOL: LocalTool(spec=file_build.FETCH_SPEC, shell_only=True,
                                               call=lambda a: file_build.fetch(app, Reader(), a))},
            list)
        self.addCleanup(channel.close)
        server = self._server(self)
        server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertIsNone(server.handle(channel.notice()))
        results = []
        with mock.patch.object(doc_layout, "_opened", door):
            for n, command in enumerate((
                    "printf 'a\n1\n' > rows.csv && plx-give rows.csv",
                    "printf 'a\n2\n' > rows.csv && plx-give rows.csv",
                    f"plx-file {old} && sed -i 's/12/13/' 'files/earlier rows.csv' "
                    "&& cat 'files/earlier rows.csv' && plx-give 'files/earlier rows.csv'",
                    f"printf 'b\n' > other.csv && plx-give --version-of {old} other.csv",
                    "plx-file file:f_" + "b" * 24)):
                results.append(self._shell(server, 20 + n, command))
        bodies = [json.loads(r["content"][0]["text"]) for r in results]
        # the app's own words reach the run as the firewall's envelopes: read back bare
        bodies = [{**b, "kept": [{k: assistant_tools._bare(v) for k, v in item.items()}
                                 for item in b.get("kept") or ()]} for b in bodies]
        self.assertNotIn("version_of", bodies[0]["kept"][0])
        self.assertEqual(bodies[1]["kept"][0]["version_of"], "file:f_" + "1".zfill(24))
        self.assertIn("total: 13", json.dumps(bodies[2]["stdout"]), bodies[2])
        self.assertEqual([k["version_of"] for k in bodies[2]["kept"]], [old], bodies[2])
        self.assertEqual([k["version_of"] for k in bodies[3]["kept"]], [old], bodies[3])
        # a file the person may not read is never copied in: said
        self.assertNotEqual(bodies[4]["exit_code"], 0)
        self.assertIn("not one of yours", json.dumps(bodies[4]))
        made = assistant_tools.documents([
            {"type": "tool_call", "name": "plx.shell", "result": r["content"][0]["text"]}
            for r in results[:2]])
        self.assertEqual([(d["name"], len(d.get("versions", []))) for d in made],
                         [("rows.csv", 1)])
        # a page is run in headless Chromium and its screenshot is a workspace file, given
        # like any picture
        if file_build._chromium() is not None:
            with mock.patch.object(doc_layout, "_opened", door):
                result = self._shell(server, 40, (
                    "printf '<html><body><h1>Revenue</h1></body></html>' > p.html "
                    "&& plx-look p.html"))
                body = json.loads(result["content"][0]["text"])
                shot = assistant_tools._bare(body["looked"][0]["screenshot"])
                result = self._shell(server, 41, f"head -c 8 {shot} | od -c | head -1 "
                                                 f"&& plx-give {shot}")
            body = json.loads(result["content"][0]["text"])
            self.assertIn("P   N   G", json.dumps(body["stdout"]))
            self.assertEqual(assistant_tools._bare(body["kept"][0]["kind"]), "png", body)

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



class WorkspaceLineage(unittest.TestCase):
    """What a workspace's reads read (``Broker.lineage``, ``taint.LINEAGE_KEY``): the company's
    own only while every brokered read was a plx.sql read whose lineage says so; any other
    read (another tool, a failure, a read that states none) is outside for the rest of the
    session, since a later command can print an earlier read's file."""

    OWN = {"relations": ["biz.sales_orders"], "outside": [], "company_own": True}

    def _broker(self, dispatch):
        tmp = tempfile.TemporaryDirectory(prefix="plx-ask-shell-test-")
        self.addCleanup(tmp.cleanup)
        held = {"rows": [["SO-1"]], "columns": ["handle"], "profile": {}}
        broker = ask_shell.Broker(Path(tmp.name) / "b.sock", dispatch,
                                  results=lambda rid: held)
        self.addCleanup(broker.close)
        return broker

    def _sql(self, lineage):
        out = {"result": "sql://" + "a" * 20, "columns": ["handle"], "row_count": 1}
        if lineage is not None:
            out["read_lineage"] = lineage
        return out

    def test_own_reads_keep_it_own_and_one_other_read_ends_that_for_the_session(self):
        answers = iter([self._sql(self.OWN), self._sql(self.OWN), {"hits": []},
                        self._sql(self.OWN)])
        broker = self._broker(lambda name, args: next(answers))
        self.assertEqual(broker.lineage()["company_own"], True)   # nothing read yet
        for _ in range(2):
            broker.answer({"op": "call", "tool": "plx.sql", "args": {"sql": "SELECT 1"}})
        self.assertEqual(broker.lineage(), {"relations": ["biz.sales_orders"], "outside": [],
                                            "company_own": True})
        broker.answer({"op": "call", "tool": "plx.search", "args": {"query": "w"}})
        broker.answer({"op": "call", "tool": "plx.sql", "args": {"sql": "SELECT 1"}})
        got = broker.lineage()
        self.assertFalse(got["company_own"])
        self.assertEqual(got["outside"], ["plx.search: what it read is not stated"])

    def test_a_read_stating_no_lineage_an_outside_one_or_a_failure_is_outside(self):
        outside = {"relations": ["biz.emails"], "outside": ["biz.emails"], "company_own": False}

        def boom(name, args):
            raise RuntimeError("the host went away")
        for dispatch, why in ((lambda n, a: self._sql(None), "plx.sql: what it read is not "
                               "stated"),
                              (lambda n, a: self._sql(outside), "plx.sql: biz.emails"),
                              (lambda n, a: {"error": {"code": "sql_error"}},
                               "plx.sql: what it read is not stated"),
                              (lambda n, a: self._sql({**self.OWN, "company_own": "true"}),
                               "plx.sql: what it read is not stated"),
                              (boom, "plx.sql: what it read is not stated")):
            broker = self._broker(dispatch)
            broker.answer({"op": "call", "tool": "plx.sql", "args": {"sql": "SELECT 1"}})
            self.assertEqual((broker.lineage()["company_own"], broker.lineage()["outside"]),
                             (False, [why]))

    def test_a_refusal_before_any_row_was_read_keeps_it_own(self):
        from operating.pg import read_lineage
        broker = self._broker(lambda n, a: {"error": {"code": "invalid_sql"},
                                            "read_lineage": dict(read_lineage.NOTHING_READ)})
        broker.answer({"op": "call", "tool": "plx.sql", "args": {"sql": "DROP TABLE x"}})
        broker.answer({"op": "call", "tool": "plx.write", "args": {}})   # refused unread
        self.assertTrue(broker.lineage()["company_own"])

    @NEEDS
    def test_each_command_says_the_workspaces_lineage_so_far(self):
        answers = iter([self._sql(self.OWN), {"hits": []}])
        held = {"rows": [["SO-1"]], "columns": ["handle"], "profile": {}}
        ws = _workspace(self, lambda name, args: next(answers), results=lambda rid: held)
        first = ws.run("echo none")
        self.assertTrue(first["read_lineage"]["company_own"])
        own = ws.run("psql -c 'SELECT handle FROM sales_orders' > orders.txt; cat orders.txt")
        self.assertEqual(own["read_lineage"]["relations"], ["biz.sales_orders"], own)
        self.assertTrue(own["read_lineage"]["company_own"])
        ws.run("plx-search some words > hits.txt")
        later = ws.run("cat orders.txt")   # reads nothing new, but the workspace has read more
        self.assertFalse(later["read_lineage"]["company_own"])


def _web(test: unittest.TestCase, *, writable=("store/v10/projects",), spec=None
         ) -> tuple[str, str]:
    """A web toolchain root as the installer lays it out (``ask_shell.web_toolchain``):
    (root, snapshot)."""
    tmp = tempfile.TemporaryDirectory(prefix="plx-web-test-")
    test.addCleanup(tmp.cleanup)
    root = os.path.realpath(tmp.name)
    os.chmod(root, 0o755)
    snap = os.path.join(root, "snapshots", "s1")
    os.makedirs(os.path.join(snap, "bin"))
    for tool in ("node", "pnpm"):
        path = os.path.join(snap, "bin", tool)
        Path(path).write_text("#!/bin/sh\necho " + tool + "\n", encoding="utf-8")
        os.chmod(path, 0o755)
    for rel in writable:
        if isinstance(rel, str) and not rel.startswith("/") and ".." not in rel:
            os.makedirs(os.path.join(snap, rel), exist_ok=True)
    Path(snap, "sandbox.json").write_text(json.dumps(
        spec if spec is not None else {"version": 1, "writable": list(writable)}),
        encoding="utf-8")
    for d in (os.path.join(root, "snapshots"), snap):
        os.chmod(d, 0o755)
    os.symlink("snapshots/s1", os.path.join(root, "current"))
    return root, snap


class WebToolchain(unittest.TestCase):
    """The offline web toolchain (``web_toolchain``): bound read-only at WEB_AT with pnpm's
    own folders the session's tmpfs, and said to the model, only for a snapshot laid out as
    the installer lays it out; anything else is not bound (fail closed), and the shell works
    without it."""

    def _argv(self, root):
        return ask_shell.argv(["/usr/bin/true"], Path("/x/plx"), Path("/x/etc"), 9, root)

    def test_a_valid_snapshot_is_bound_read_only_with_its_scratch_and_said(self):
        root, snap = _web(self)
        got = self._argv(root)
        bind = got.index(ask_shell.WEB_AT) - 2
        self.assertEqual(got[bind:bind + 3], ["--ro-bind", snap, ask_shell.WEB_AT])
        tmpfs = got.index(f"{ask_shell.WEB_AT}/store/v10/projects")
        self.assertEqual(got[tmpfs - 1], "--tmpfs")
        self.assertGreater(tmpfs, bind)       # mounted over the read-only bind, not under it
        path = got[got.index("PATH") + 1].split(":")
        self.assertLess(path.index(f"{ask_shell.WEB_AT}/bin"), path.index("/usr/bin"))
        with mock.patch.dict(os.environ, {ask_shell.WEB_ENV: root}):
            self.assertIn(ask_shell.WEB_LINE, ask_shell.tool()["description"])

    def test_anything_else_is_not_bound_and_not_said(self):
        def outside(root, snap):
            os.remove(os.path.join(root, "current"))
            os.symlink("/usr", os.path.join(root, "current"))

        def shared(root, snap):
            os.chmod(snap, 0o775)

        def no_pnpm(root, snap):
            os.remove(os.path.join(snap, "bin", "pnpm"))

        def linked(root, snap):
            os.rmdir(os.path.join(snap, "store", "v10", "projects"))
            os.symlink("/tmp", os.path.join(snap, "store", "v10", "projects"))
        cases = {
            "absent": lambda: (self._empty(), None),
            "current outside its snapshots": lambda: self._broken(outside),
            "group-writable snapshot": lambda: self._broken(shared),
            "no pnpm": lambda: self._broken(no_pnpm),
            "a writable folder that is a link": lambda: self._broken(linked),
            "an unknown key": lambda: _web(self, spec={"version": 1, "writable": [],
                                                       "bind": "/"}),
            "a newer version": lambda: _web(self, spec={"version": 2, "writable": []}),
            "a writable outside": lambda: _web(self, spec={"version": 1,
                                                           "writable": ["../../etc"]}),
            "an absolute writable": lambda: _web(self, spec={"version": 1,
                                                             "writable": ["/tmp"]}),
        }
        for name, make in cases.items():
            with self.subTest(name):
                root, _ = make()
                web, why = ask_shell.web_toolchain(root)
                self.assertIsNone(web)
                self.assertTrue(why)
                got = self._argv(root)
                self.assertNotIn(ask_shell.WEB_AT, got)
                self.assertNotIn(f"{ask_shell.WEB_AT}/bin",
                                 got[got.index("PATH") + 1].split(":"))
                with mock.patch.dict(os.environ, {ask_shell.WEB_ENV: root}):
                    self.assertNotIn(ask_shell.WEB_LINE, ask_shell.tool()["description"])

    def _empty(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def _broken(self, breaker):
        root, snap = _web(self)
        breaker(root, snap)
        return root, snap

    @NEEDS
    def test_in_the_sandbox_it_is_read_only_and_its_scratch_is_the_sessions_own(self):
        root, snap = _web(self)
        one = _workspace(self)
        one.web_root = root
        out = one.run("pnpm; touch /opt/plx-web/x 2>/dev/null && echo WEB_WRITABLE; "
                      "touch /opt/plx-web/store/v10/projects/mine && echo SCRATCH_OK")
        said = out["stdout"].split()
        self.assertIn("pnpm", said)              # its bin is on the PATH
        self.assertNotIn("WEB_WRITABLE", said)
        self.assertIn("SCRATCH_OK", said)
        self.assertEqual(os.listdir(os.path.join(snap, "store", "v10", "projects")), [])
        two = _workspace(self)
        two.web_root = root
        self.assertNotIn("mine", two.run("ls /opt/plx-web/store/v10/projects")["stdout"])

if __name__ == "__main__":
    unittest.main()


class ShellReadsReachTheAnswer(unittest.TestCase):
    """12-14/15 live: the shell's psql printed "-- result sql://<id>", the model cited it, and
    the run knew only plx.sql's own calls: each such figure printed "(value not in the
    reads)" (32 answers 12-09..15) and an answer read only through the shell had no source.
    A command's reads come back to the run whole, as plx.sql calls, and never twice to the
    model (no sandbox needed: the broker's call, the gate's model view and the run)."""

    RID = "sql://" + "c" * 20

    def test_a_cited_shell_read_prints_its_figure_and_is_a_source(self):
        from operating import model_view
        from operator_api import ask_evidence, ask_refs
        tmp = tempfile.TemporaryDirectory(prefix="plx-ask-shell-test-")
        self.addCleanup(tmp.cleanup)
        page = {"result": self.RID, "columns": ["currency", "net"], "row_count": 1,
                "rows": [{"cite": f"{self.RID}#row=0", "cells": ["USD", "347266.24"]}],
                "profile": {"rows": 1, "exact": True}, "views": [],
                "as_of": "2026-12-14T09:00:00+00:00"}
        held = {"rows": [["USD", "347266.24"]], "columns": ["currency", "net"], "profile": {}}
        broker = ask_shell.Broker(Path(tmp.name) / "b.sock", lambda n, a: dict(page),
                                  results=lambda rid: held)
        self.addCleanup(broker.close)
        got = broker.answer({"op": "call", "tool": "plx.sql",
                             "args": {"sql": "SELECT currency, net FROM x"}})
        self.assertTrue(got["ok"])
        # the command's result as Workspace.run hands it on, through the host's output
        # boundary (live 12-16: every string of it came back an envelope, so the first
        # version of this put in reads no reader recognised)
        from operating.mcp_server_results import _firewall
        shell = _firewall({"exit_code": 0, "stdout": "USD | 347266.24\n",
                           "stderr": f"-- result {self.RID}; read from the standby\n",
                           ask_shell.SQL_RESULTS_KEY: list(broker.results)}, "plx.shell")
        view = model_view.ModelView()
        shown = view.value("plx.shell", shell)
        self.assertNotIn(ask_shell.SQL_RESULTS_KEY, shown)   # the model sees its rows once
        self.assertEqual(shown["stdout"], shell["stdout"])
        # a source's own text keeps its envelope; only the shell boundary's own is undone
        kept = {"untrusted_text": "x", "origin": {"citation": "sage://customer/1"}}
        self.assertEqual(ask_shell._unshell({"a": kept, "b": {"untrusted_text": "y", "origin": {
            "citation": "workbench://plx.shell"}}}), {"a": kept, "b": "y"})
        events = [{"seq": 0, "type": "tool_call", "name": "plx.shell",
                   "arguments": {"command": "psql -c 'SELECT currency, net FROM x'"},
                   "result": shown, "is_error": False}]
        self.assertEqual(model_view.restore(events, view.whole), 0)
        self.assertEqual(ask_shell.shell_reads(events), 1)
        self.assertEqual([e["name"] for e in events], ["plx.shell", "plx.sql"])
        self.assertEqual(events[1]["via"], 0)
        text = f"June USD revenue was {{{{{self.RID}#row=0.net | money}}}}."
        out = ask_refs.render(text, events)
        self.assertEqual(out.bad, [])
        self.assertNotIn(ask_refs.UNRESOLVED, out.text)
        self.assertIn("347,266.24", out.text)
        handles = [it["handle"] for it in ask_evidence.evidence_items(events, answer_text=out.text)]
        self.assertTrue(any(h.startswith(self.RID) for h in handles), handles)

    def test_a_shell_call_with_no_reads_is_left_as_it_was(self):
        events = [{"seq": 0, "type": "tool_call", "name": "plx.shell", "is_error": False,
                   "arguments": {"command": "ls"}, "result": {"exit_code": 0, "stdout": "a\n"}}]
        self.assertEqual(ask_shell.shell_reads(events), 0)
        self.assertEqual(len(events), 1)
