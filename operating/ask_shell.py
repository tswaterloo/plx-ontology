"""``plx.shell``: the Ask's own workspace, a bash shell with python and the person's data, the
way an analyst works at a terminal (owner 12-08: the same general tools Claude has).

One workspace per Ask session (``Workspace``): one bubblewrap sandbox kept for the session,
whose first process is the runner (``ask_shell_client/lib/plx_runner.py``) that runs each
command as ``bash -c`` in ``/work`` (files stay for the session; every process a command
started ends with it), and a broker (``Broker``) answering the sandbox's data requests AS THE
SESSION'S PERSON. The sandbox (``argv``):

- no network at all (its own empty network namespace: only ``lo``); the one way out is the
  broker's Unix socket, bound read-only at ``/plx/broker.sock``;
- a read-only filesystem: ``/usr``, the analysis Python (``sys.prefix`` of a venv), the client
  at ``/opt/plx``, the file skills at ``/opt/plx-skills``, the offline web toolchain at
  ``/opt/plx-web`` where one is installed (``web_toolchain``: the folders pnpm writes in its
  store are the session's own tmpfs) and a synthetic ``/etc/passwd``; nothing else of the host (no ``/etc/plx``,
  no home, no ``/data/plx-state``, no ``/var``, no capture store, no Postgres socket);
- ``/work`` and ``/tmp`` are tmpfs of their own, capped (``WORK_ENV``, ``TMP_ENV``): nothing the
  sandbox writes reaches the host's disk, and a command's output is kept in ``/work/.plx/out``
  up to ``OUT_ENV`` a stream (past it counted, not kept, and said);
- seeing what it made (``plx-look``, ``plx-show``): the fonts (``/etc/fonts``) and
  LibreOffice's own configuration (``/etc/libreoffice``), read-only, so it and poppler draw
  text; the pictures a command asks to
  show come back with its answer and reach the model as images (``_pictures``,
  ``operating.page_images``: a large one in parts);
- giving what it made (``plx-give``): the one way a file leaves the sandbox. The runner lists
  the files a command gave; the host reads each one out in pieces into a 0700 folder of its own
  directory (``Workspace._give``), hands them to the session's app through its channel
  (``local_channel.GIVE_TOOL``: ``operator_api.file_build.give``, the keeping plx.build_file
  uses, for the session's person only) and removes them; the command's result says what was
  kept (``kept``, which the answer lists to download) or why not (``not_kept``);
- versions, never second files: a path given again, the edited copy ``plx-file`` made of a
  file the person may read (``local_channel.FILE_TOOL``: ``operator_api.file_build.fetch``,
  plx.look's door, piece by piece through the broker), or a file named ``--version-of`` is
  given as that file's next version (``version_of``; the app checks the person may open it);
  a page ``plx-look`` ran in headless Chromium comes back as its screenshot, written into
  the sandbox under ``LOOK_DIR`` (the runner writes nowhere else) for ``plx-give``;
- an empty environment (``--clearenv``: no secret, ticket, DSN or key reaches it), uid
  ``nobody``, every capability dropped, its own user/mount/PID/IPC/network namespaces (the only
  types the API unit allows, ``deploy/ask-shell``), no file descriptor of the host;
- a seccomp filter (``seccomp_program``, defence in depth): no new namespace (``unshare``,
  ``setns``, ``clone`` with a ``CLONE_NEW*`` flag; ``clone3`` answers ENOSYS so the C library
  uses ``clone``), no mount calls, no ``io_uring``, ``bpf``, ``perf_event_open``, keyring,
  ``ptrace``, cross-process memory or ``userfaultfd``; another architecture's calls kill it;
- system protection only: each process's address space (``MEMORY_ENV``) and file size (the
  workspace's cap), at most ``PROCESSES_ENV`` processes counted in the sandbox's own user
  namespace (the API's own threads never count against it), lowest CPU and I/O priority, and
  the OOM killer takes a sandbox process before anything else. No time limit but the Ask
  session's own runaway ceiling (``operating.runaway.session_seconds``).

The data inside is never a database session: there is no Postgres connection in the sandbox,
so no role, door setting or key pack (the comms database-open key, ``operating.crypto.comms``)
can be read or changed from it. ``psql``/``plx-sql`` and python's ``plx.sql`` send the
statement to the broker, which runs it through ``plx.sql`` itself as the person (the same
checks, door, finance markings, standby route and runaway ceiling: ``dispatch`` is the
session host's own tool call) and streams back every row of the result plx.sql kept;
``plx-search`` and ``plx-read`` are ``plx.search`` and ``plx.open`` the same way, and
``plx-source`` / ``plx.source`` the captured source rows themselves (``operating.source_rows``:
every captured table and column, through the person's door for raw rows). Permissions are
therefore exactly those tools', by construction.

Host side, a session keeps only a small directory (``DIR_ENV``: socket, passwd, filter, its
owner's pid); one left by a killed host is removed by the next workspace made there
(``sweep``). Where the sandbox cannot be made (no bubblewrap, user namespaces refused: the API
unit's ``RestrictNamespaces`` or AppArmor), ``available()`` says why, the tool is not offered
and the prompt does not mention it (logged as ``ask_shell_unavailable``); host set-up:
``deploy/ask-shell/``."""
from __future__ import annotations

import base64
import datetime as dt
import decimal
import json
import logging
import os
import platform
import selectors
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

_LOG = logging.getLogger("operating.ask_shell")

TOOL_NAME = "plx.shell"
TOOL_NAMES = (TOOL_NAME,)

# the client the sandbox runs (stdlib only; pandas used when the analysis Python has it)
CLIENT_DIR = Path(__file__).with_name("ask_shell_client")
# Anthropic's public file skills (``file_skills/SOURCE.md``), read-only in the sandbox at
# SKILLS_AT, as Claude reads them where it works (``plx.skill`` gives the same files)
SKILLS_DIR = Path(__file__).with_name("file_skills")
SKILLS_AT = "/opt/plx-skills"
# the offline web toolchain (``deploy/ask-shell/web_toolchain.py``: Node.js, pnpm and a snapshot
# of npm packages with their metadata), read-only at WEB_AT when one is installed, so the
# skills' package scripts (web-artifacts-builder's) run with no network, as Claude runs them
# where it has one (``web_toolchain``)
WEB_ENV = "PLX_ASK_SHELL_WEB"      # the toolchain's root on the host: ``current`` -> snapshots/<id>
WEB_DEFAULT = "/opt/plx-web"
WEB_AT = "/opt/plx-web"
WEB_SPEC = "sandbox.json"          # the snapshot's own statement of what the sandbox needs
WEB_SCRATCH_BYTES = 64 << 20       # each folder pnpm writes in the snapshot: a session tmpfs
BWRAP = "/usr/bin/bwrap"
# outside the sandbox: drop any inherited capability (the API's CAP_DAC_READ_SEARCH: bubblewrap
# refuses to start with one), make the sandbox the OOM killer's first choice, lowest priority
LAUNCH = ("/usr/bin/setpriv", "--inh-caps=-all", "--ambient-caps=-all", "--",
          "/usr/bin/choom", "-n", "1000", "--",
          "/usr/bin/nice", "-n", "19",
          "/usr/bin/ionice", "-c", "2", "-n", "7")
NOBODY = 65534
PREFIX = "plx-ask-shell-"
DIR_ENV = "PLX_ASK_SHELL_DIR"               # where the sessions' small host directories are
MEMORY_ENV = "PLX_ASK_SHELL_MEMORY_BYTES"   # one process's address space (system protection)
PROCESSES_ENV = "PLX_ASK_SHELL_PROCESSES"   # processes in one session's sandbox
WORK_ENV = "PLX_ASK_SHELL_WORK_BYTES"       # the session's /work tmpfs (files and kept output)
TMP_ENV = "PLX_ASK_SHELL_TMP_BYTES"         # its /tmp tmpfs
OUT_ENV = "PLX_ASK_SHELL_OUT_BYTES"         # one stream of one command kept in /work/.plx/out
PROCESSES_DEFAULT = 1024
WORK_DEFAULT = 2 << 30
TMP_DEFAULT = 1 << 30
OUT_DEFAULT = 50 << 20
# how much of a command's output the reply shows; the rest is kept (up to OUT_ENV)
SHOWN_CHARS = 120_000
# rows per broker reply while a result streams (the client asks for the next until the end)
ROWS_PER_REPLY = 2000
# one request line from the sandbox (a statement, search words, a handle): host memory
REQUEST_BYTES = 8 << 20
# the broker's own tools: exactly the Ask's read tools, nothing else (fail closed): the
# session host's reads, its live source reads (``source_live``) and the session's own app
# tools the workspace may call (``local_channel.SHELL_TOOLS``: the data notebook, answered by
# the session's gate as the model's own call is)
BROKERED = ("plx.sql", "plx.search", "plx.open", "plx.source", "plx.live", "plx.notes",
            "plx.file")
# the session's reads a notebook call carries (set by the broker only; the sandbox's own is
# dropped): the plx.sql results this workspace produced, as tool-call events
READS_KEY = "@reads"
# what a command's psql/plx.sql reads returned, each as the session's own plx.sql call would
# have (12-14/15 live: the model cited the shell's "-- result sql://<id>" in its answer, but
# the run knew only plx.sql's own calls, so every such reference printed "(value not in the
# reads)" and an answer read only through the shell listed no source). The model sees the
# rows in the command's output already: ``model_view`` keeps this key from it and the run
# reads each as a plx.sql call (``shell_reads``)
SQL_RESULTS_KEY = "sql_results"
# a result's images: sent to the model as image content beside its text, never in the text
IMAGES_KEY = "_image_blocks"
# where plx-look draws in the sandbox (``ask_shell_client/lib/plx_look.LOOK_DIR``): a page's
# screenshot is written back there, a piece (protocol memory) at a time
LOOK_DIR = "/work/.plx/look"
WRITE_BYTES = 4 << 20


def _safe_name(name: Any) -> str:
    """A looked page's name as one folder of ``LOOK_DIR`` (no separator, no leading dot)."""
    base = "".join(c if c.isalnum() or c in " ._()-" else "_" for c in str(name or ""))
    return base.lstrip(". ") or "page"

DESCRIPTION = (
    "A bash shell in this question's own workspace: python3 with the installed analysis "
    "libraries, the usual command-line tools, and the person's data. `psql -c \"<SELECT>\"` "
    "(or `plx-sql`, or a statement on stdin) runs one statement exactly as plx.sql does (the "
    "same views, the same permissions) and prints every row (`--csv`, `--json` for files); "
    "in python, `import plx; plx.sql(\"<SELECT>\")` returns every row (a pandas DataFrame "
    "when pandas is installed; money as Decimal), and `plx.search(...)`, `plx.open(...)` are "
    "plx.search and plx.open; `plx-search \"<words>\"` and `plx-read <handle>` from the "
    "shell. What each source system holds, as captured (every table and column each connector "
    "read, with capture times, beside the cleaned views): `plx-source --list`, `plx-source "
    "<relation> [--where JSON] [--csv|--json]`, `plx-source --load <file.db> <relation>...` "
    "(into a SQLite file for any SQL), and in python `plx.sources()` and "
    "`plx.source(\"<relation>\", where=[[column, op, value]])` (every row; a column this person "
    "may not see is left out and named in @withheld). When a capture lags, the source itself, "
    "read now through the same door (no key reaches this workspace): `plx-live portal "
    "<relation> [--where JSON]`, `plx-live mail|sharepoint|bc [--args JSON]`, `plx-live read "
    "<handle>` and `plx.live(...)`. For the owner, psql/plx.sql also read every business schema "
    "itself by its qualified name (ontology, search, assist, biz, insights, memory, templates, "
    "plx_meta; `\\d <schema>` lists one). The data notebook: `plx-notes read [words]`, "
    "`plx-notes add \"<fact>\" sql://<id>...`, `plx-notes check <id> true|false sql://<id>...` "
    "and `plx.notes(...)`, the same rules as plx.notes. Files written under /work stay for the rest of this question. No internet. "
    "Output that does not fit the reply is kept under /work/.plx/out (read it with "
    "head/sed/grep). Files you make here reach the person only when you give them: `plx-give "
    "<file>...` keeps each file for them as it is (as Claude does, read the skill for "
    "the kind of file with plx.skill before you make it, frontend-design for a page, and look "
    "at every page, sheet or slide of it with plx-look before you give it; the result lists "
    "what was kept, or why "
    "not) and the app shows it under your answer, opening as soon as it is kept. A file given "
    "again from the same path, or an edited copy plx-file made, is kept as that file's next "
    "version, never a second file (`plx-give --version-of file:<id> <file>` names the file "
    "another path replaces): fix a page with a small edit (sed, python) and give it again. "
    "`plx-file <handle>...` copies a file they may read into /work/files/ to read, run or "
    "edit: one made earlier in this chat or another (file:<id>), an upload, a SharePoint "
    "file, a mail attachment. Each command is a new shell (cd and variables do not carry over; files "
    "do). To see a file as the person would (a workbook, document, deck, PDF, page or chart "
    "you made, or theirs): `plx-look <file> [--pages 1,3-5] [--parts 1-4] [--dpi N]` "
    "renders it (a spreadsheet: each sheet whole, as on screen) and shows you its pages as "
    "images (an HTML page: the app runs and uses it in headless Chromium, as the person will see it, and shows you its screenshot with what it reports going wrong; the screenshot is saved as /work/.plx/look/<page>/page-1.png, which plx-give gives as a picture); `plx-show <picture>... [--parts ..]` shows any picture in /work. "
    "Protection of the machine only: /work holds {work}, /tmp {tmp}, one command's "
    "output is kept up to {out} a stream, one process may use {memory} of memory, at most "
    "{processes} processes.")


def _memory_default() -> int:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 4
    except (ValueError, OSError):
        return 8 << 30


def _positive(name: str, default: int) -> int:
    """A positive integer from the environment; an unreadable value keeps the default (said)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        _LOG.warning(json.dumps({"ask_shell_setting_ignored": name, "value": raw,
                                 "kept": default}))
        return default
    return value


def memory_bytes() -> int:
    return _positive(MEMORY_ENV, _memory_default())


def processes() -> int:
    return _positive(PROCESSES_ENV, PROCESSES_DEFAULT)


def work_bytes() -> int:
    return _positive(WORK_ENV, WORK_DEFAULT)


def tmp_bytes() -> int:
    return _positive(TMP_ENV, TMP_DEFAULT)


def out_bytes() -> int:
    return _positive(OUT_ENV, OUT_DEFAULT)


def _size(n: int) -> str:
    return f"{n / (1 << 30):.0f} GB" if n >= 1 << 30 else f"{n / (1 << 20):.0f} MB"


# said only where a toolchain is bound (``web_toolchain``): what it is, never how to design
WEB_LINE = (" Node.js and pnpm are here with an offline copy of npm packages and their "
            "dependencies (" + WEB_AT + "/README.md lists them and what a build here needs), "
            "so the skills' package scripts (web-artifacts-builder's) run here; a page they "
            "bundle into one HTML file is looked at with plx-look and given with plx-give.")


def tool() -> dict[str, Any]:
    web, _ = web_toolchain()
    return {"name": TOOL_NAME,
            "description": DESCRIPTION.format(work=_size(work_bytes()), tmp=_size(tmp_bytes()),
                                              out=_size(out_bytes()),
                                              memory=_size(memory_bytes()),
                                              processes=processes()) + (WEB_LINE if web else ""),
            "inputSchema": {"type": "object", "additionalProperties": False,
                            "required": ["command"],
                            "properties": {"command": {"type": "string", "minLength": 1,
                                                       "description": "bash to run in /work"}}},
            # reads only: it writes nothing but its own scratch, never a business system
            "annotations": {"readOnlyHint": True}}


_WEB_SAID: set[tuple[str, str]] = set()


def web_toolchain(root: Optional[str] = None
                  ) -> tuple[Optional[tuple[str, tuple[str, ...]]], str]:
    """The installed web toolchain the sandbox binds at WEB_AT: ``((snapshot, writable), "")``
    or ``(None, why not)``. Fails closed: the snapshot ``current`` names must be a folder of
    the root's own ``snapshots/`` (never another host path), neither writable by group or
    others, with its ``bin/node`` and ``bin/pnpm``, and its ``sandbox.json`` exactly
    ``{"version": 1, "writable": [relative folders inside it]}`` (the folders pnpm writes in
    the store, each mounted as the session's own tmpfs). Anything else is not bound, and why
    is logged once per root and reason (``ask_shell_web``); the shell works without it.
    ``root``: another root than the host's (the installer's check of a snapshot it stages)."""
    root = os.path.realpath(root or os.environ.get(WEB_ENV, "").strip() or WEB_DEFAULT)
    why = _web_refusal(root)
    if isinstance(why, tuple):
        return why, ""
    if (root, why) not in _WEB_SAID:
        _WEB_SAID.add((root, why))
        (_LOG.info if why.startswith("none installed") else _LOG.warning)(
            json.dumps({"ask_shell_web": why, "root": root}))
    return None, why


def _web_refusal(root: str) -> Any:
    """``(snapshot, writable)`` for a valid toolchain under ``root``, else why not (str)."""
    current = os.path.join(root, "current")
    if not os.path.lexists(current):
        return f"none installed ({current} does not exist)"
    snapshot = os.path.realpath(current)
    if os.path.dirname(snapshot) != os.path.join(root, "snapshots") \
            or not os.path.isdir(snapshot):
        return f"{current} is not a folder of {root}/snapshots"
    for path in (root, os.path.dirname(snapshot), snapshot):
        if os.stat(path).st_mode & 0o022:
            return f"{path} is writable by group or others"
    for tool in ("node", "pnpm"):
        if not os.access(os.path.join(snapshot, "bin", tool), os.X_OK):
            return f"{snapshot}/bin/{tool} is missing"
    try:
        with open(os.path.join(snapshot, WEB_SPEC), encoding="utf-8") as fh:
            spec = json.load(fh)
    except (OSError, ValueError) as exc:
        return f"{WEB_SPEC} unreadable: {type(exc).__name__}"
    if not isinstance(spec, dict) or set(spec) != {"version", "writable"} \
            or spec["version"] != 1 or not isinstance(spec["writable"], list):
        return f"{WEB_SPEC} is not {{version: 1, writable: [...]}}"
    writable = []
    for rel in spec["writable"]:
        if not isinstance(rel, str) or not rel or rel.startswith("/") \
                or os.path.normpath(rel) != rel or ".." in rel.split("/"):
            return f"{WEB_SPEC}: {rel!r} is not a plain relative folder"
        full = os.path.join(snapshot, rel)
        if os.path.islink(full) or not os.path.isdir(full) \
                or os.path.realpath(full) != full:
            return f"{WEB_SPEC}: {rel} is not a folder of the snapshot"
        writable.append(rel)
    return snapshot, tuple(writable)


def analysis_prefix() -> Optional[str]:
    """The analysis Python's venv (``sys.prefix``), bound read-only at the same path; None
    for the system Python (already under /usr) or a prefix that is not a venv."""
    prefix = os.path.realpath(sys.prefix)
    if prefix in ("/", "/usr") or not os.path.isfile(os.path.join(prefix, "pyvenv.cfg")):
        return None
    return prefix


# ---------------------------------------------------------------------------------------------
# seccomp (classic BPF, as bubblewrap's --seccomp takes it)

# (audit arch, syscall numbers) per machine; the numbers are the kernel's own tables
# (x86_64: asm/unistd_64.h; aarch64: asm-generic/unistd.h), checked against the headers by
# operating.tests.test_ask_shell where they are installed
_ARCHES = {
    "x86_64": (0xC000003E, {
        "unshare": 272, "setns": 308, "mount": 165, "umount2": 166, "pivot_root": 155,
        "chroot": 161, "bpf": 321, "io_uring_setup": 425, "io_uring_enter": 426,
        "io_uring_register": 427, "perf_event_open": 298, "keyctl": 250, "add_key": 248,
        "request_key": 249, "ptrace": 101, "process_vm_readv": 310, "process_vm_writev": 311,
        "userfaultfd": 323, "open_tree": 428, "move_mount": 429, "fsopen": 430,
        "fsconfig": 431, "fsmount": 432, "fspick": 433, "mount_setattr": 442,
        "clone": 56, "clone3": 435}),
    "aarch64": (0xC00000B7, {
        "unshare": 97, "setns": 268, "mount": 40, "umount2": 39, "pivot_root": 41,
        "chroot": 51, "bpf": 280, "io_uring_setup": 425, "io_uring_enter": 426,
        "io_uring_register": 427, "perf_event_open": 241, "keyctl": 219, "add_key": 217,
        "request_key": 218, "ptrace": 117, "process_vm_readv": 270, "process_vm_writev": 271,
        "userfaultfd": 282, "open_tree": 428, "move_mount": 429, "fsopen": 430,
        "fsconfig": 431, "fsmount": 432, "fspick": 433, "mount_setattr": 442,
        "clone": 220, "clone3": 435}),
}
DENIED = ("unshare", "setns", "mount", "umount2", "pivot_root", "chroot", "bpf",
          "io_uring_setup", "io_uring_enter", "io_uring_register", "perf_event_open", "keyctl",
          "add_key", "request_key", "ptrace", "process_vm_readv", "process_vm_writev",
          "userfaultfd", "open_tree", "move_mount", "fsopen", "fsconfig", "fsmount", "fspick",
          "mount_setattr")
# CLONE_NEWNS | NEWCGROUP | NEWUTS | NEWIPC | NEWUSER | NEWPID | NEWNET | NEWTIME
CLONE_NEW = 0x00020000 | 0x02000000 | 0x04000000 | 0x08000000 | 0x10000000 | 0x20000000 \
    | 0x40000000 | 0x00000080
_RET_ALLOW, _RET_KILL = 0x7FFF0000, 0x80000000
_EPERM, _ENOSYS = 0x00050000 | 1, 0x00050000 | 38


def seccomp_program(machine: Optional[str] = None) -> bytes:
    """The sandbox's seccomp filter for ``machine`` (default: this one) as bubblewrap reads it
    (``struct sock_filter`` array). Unknown machine: ``RuntimeError`` (no sandbox, said)."""
    machine = machine or platform.machine()
    if machine not in _ARCHES:
        raise RuntimeError(f"no seccomp table for {machine}")
    arch, nr = _ARCHES[machine]
    LD, JEQ, JGE, JSET, RET = 0x20, 0x15, 0x35, 0x45, 0x06
    prog: list[tuple[int, int, int, int]] = []
    kill_jumps: list[int] = []   # indexes whose false/true branch goes to the kill return

    def emit(code: int, jt: int, jf: int, k: int) -> int:
        prog.append((code, jt, jf, k))
        return len(prog) - 1
    emit(LD, 0, 0, 4)                         # A = arch
    kill_jumps.append(emit(JEQ, 0, -1, arch))  # not this arch: kill
    emit(LD, 0, 0, 0)                         # A = syscall number
    if machine == "x86_64":                   # the x32 ABI's calls: kill
        kill_jumps.append(emit(JGE, -1, 0, 0x40000000))
    for name in DENIED:
        emit(JEQ, 0, 1, nr[name])
        emit(RET, 0, 0, _EPERM)
    emit(JEQ, 0, 1, nr["clone3"])
    emit(RET, 0, 0, _ENOSYS)
    emit(JEQ, 0, 3, nr["clone"])
    emit(LD, 0, 0, 16)                        # A = low word of clone's flags
    emit(JSET, 0, 1, CLONE_NEW)
    emit(RET, 0, 0, _EPERM)
    emit(RET, 0, 0, _RET_ALLOW)
    kill = emit(RET, 0, 0, _RET_KILL)
    for i in kill_jumps:
        code, jt, jf, k = prog[i]
        off = kill - i - 1
        prog[i] = (code, off if jt == -1 else jt, off if jf == -1 else jf, k)
    return b"".join(struct.pack("=HBBI", *ins) for ins in prog)


# ---------------------------------------------------------------------------------------------
# the sandbox's command line

def argv(inner: list[str], plx_dir: Path, etc_dir: Path, seccomp_fd: int,
         web_root: Optional[str] = None) -> list[str]:
    """The whole command line of one sandbox running ``inner`` (see the module docstring)."""
    work, tmp = work_bytes(), tmp_bytes()
    out = [*LAUNCH, BWRAP,
           "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-net",
           "--die-with-parent", "--new-session", "--clearenv",
           "--uid", str(NOBODY), "--gid", str(NOBODY),
           "--cap-drop", "ALL", "--seccomp", str(seccomp_fd),
           "--ro-bind", "/usr", "/usr",
           "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
           "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/sbin", "/sbin",
           "--proc", "/proc", "--dev", "/dev",
           "--size", str(tmp), "--tmpfs", "/tmp",
           "--size", str(work), "--tmpfs", "/work",
           "--dir", "/etc",
           "--ro-bind", str(etc_dir / "passwd"), "/etc/passwd",
           "--ro-bind", str(etc_dir / "group"), "/etc/group",
           # loader cache, time zone and the alternatives symlinks (awk, pager): no secret
           "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
           "--ro-bind-try", "/etc/localtime", "/etc/localtime",
           "--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
           # fonts for drawing pages (plx-look): configuration only, no secret
           "--ro-bind-try", "/etc/fonts", "/etc/fonts",
           "--ro-bind-try", "/etc/libreoffice", "/etc/libreoffice",
           "--ro-bind", str(CLIENT_DIR), "/opt/plx",
           "--ro-bind", str(SKILLS_DIR), SKILLS_AT,
           "--ro-bind", str(plx_dir), "/plx",
           "--chdir", "/work"]
    web, _ = web_toolchain(web_root)
    if web:
        snapshot, writable = web
        out += ["--ro-bind", snapshot, WEB_AT]
        for rel in writable:
            out += ["--size", str(WEB_SCRATCH_BYTES), "--tmpfs", f"{WEB_AT}/{rel}"]
    prefix = analysis_prefix()
    path = "/opt/plx/bin:" + (f"{prefix}/bin:" if prefix else "") \
        + (f"{WEB_AT}/bin:" if web else "") + "/usr/bin"
    if prefix:
        out += ["--ro-bind", prefix, prefix]
    env = {"HOME": "/work", "PATH": path, "LANG": "C.UTF-8", "TMPDIR": "/tmp",
           "PYTHONPATH": "/opt/plx/lib", "PYTHONDONTWRITEBYTECODE": "1",
           "MPLBACKEND": "Agg", "PLX_BROKER": "/plx/broker.sock", "USER": "nobody",
           "PLX_SHOWN_BYTES": str(SHOWN_CHARS * 4), "PLX_OUT_BYTES": str(out_bytes())}
    for name, value in env.items():
        out += ["--setenv", name, value]
    limit_as, limit_proc, limit_file = memory_bytes(), processes(), max(work, tmp)
    # the limits are set inside the sandbox's own user namespace (the process count is then
    # the sandbox's alone) and cannot be raised from it (no capability)
    return out + ["--", "/usr/bin/prlimit", f"--nproc={limit_proc}:{limit_proc}",
                  f"--as={limit_as}:{limit_as}", f"--fsize={limit_file}:{limit_file}",
                  "--", *inner]


def _pictures(shown: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """What the runner sent of the pictures a command asked to show: what to say of each
    and the image blocks the model is shown (``page_images``: a large one in parts)."""
    from operating import page_images
    said, blocks = [], []
    for item in shown:
        if not isinstance(item, Mapping):
            continue
        one: dict[str, Any] = {"picture": item.get("path")}
        if item.get("why") or not isinstance(item.get("data"), str):
            one["not_shown"] = item.get("why") or "nothing was sent"
            said.append(one)
            continue
        try:
            data = base64.b64decode(item["data"], validate=True)
        except ValueError:
            one["not_shown"] = "unreadable"
            said.append(one)
            continue
        asked = [int(p) for p in item.get("parts") or [] if isinstance(p, int)]
        got = page_images.parts(data, asked or list(range(1, page_images.LOOK + 1)))
        blocks += got.blocks
        one["images"] = len(got.blocks)
        if got.count > 1:
            one["parts"] = got.count
            one["rows_by_columns"] = list(got.grid)
            one["shown_parts"] = [p for p in (asked or range(1, page_images.LOOK + 1))
                                  if p <= got.count]
        if got.why:
            one["not_shown"] = got.why
        said.append(one)
    return said, blocks


RUNNER = ["/usr/bin/python3", "-I", "-S", "/opt/plx/lib/plx_runner.py"]

_AVAILABLE: Optional[tuple[bool, str]] = None
_AVAILABLE_LOCK = threading.Lock()


def available() -> tuple[bool, str]:
    """(the sandbox can be made here, why not): one real sandbox started (``argv`` running
    ``true``), once per process. Unavailable is logged (``ask_shell_unavailable``)."""
    global _AVAILABLE
    with _AVAILABLE_LOCK:
        if _AVAILABLE is None:
            _AVAILABLE = _probe()
            if not _AVAILABLE[0]:
                _LOG.warning(json.dumps({"ask_shell_unavailable": _AVAILABLE[1]}))
        return _AVAILABLE


def _probe() -> tuple[bool, str]:
    for binary in (BWRAP, *[p for p in LAUNCH if p.startswith("/")]):
        if not os.access(binary, os.X_OK):
            return False, f"{binary} is not installed"
    try:
        program = seccomp_program()
    except RuntimeError as exc:
        return False, str(exc)
    with tempfile.TemporaryDirectory(prefix="plx-ask-shell-probe-") as tmp:
        plx_dir, etc_dir = _dirs(Path(tmp))
        with _filter_fd(program) as fd:
            try:
                done = subprocess.run(argv(["/usr/bin/true"], plx_dir, etc_dir, fd), env={},
                                      stdin=subprocess.DEVNULL, capture_output=True,
                                      pass_fds=(fd,), timeout=60)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return False, f"bubblewrap did not start: {type(exc).__name__}"
        if done.returncode != 0:
            said = (done.stderr or b"").decode("utf-8", "replace").strip()
            return False, f"bubblewrap refused: {said or done.returncode}"
    return True, ""


class _filter_fd:
    """A readable descriptor holding ``program`` (bubblewrap reads it once at start)."""

    def __init__(self, program: bytes) -> None:
        self.program = program
        self.fd = -1

    def __enter__(self) -> int:
        read, write = os.pipe()
        os.write(write, self.program)   # far below the pipe's buffer
        os.close(write)
        self.fd = read
        return read

    def __exit__(self, *exc: Any) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass   # bubblewrap's own copy is gone with it; ours may already be closed


def _dirs(root: Path) -> tuple[Path, Path]:
    """``root``/plx (/plx: the broker socket; read-only inside) and ``root``/etc (the
    synthetic passwd and group)."""
    plx_dir, etc_dir = root / "plx", root / "etc"
    for d in (plx_dir, etc_dir):
        d.mkdir(mode=0o700, exist_ok=True)
    (etc_dir / "passwd").write_text(f"nobody:x:{NOBODY}:{NOBODY}:nobody:/work:/usr/bin/bash\n",
                                    encoding="utf-8")
    (etc_dir / "group").write_text(f"nogroup:x:{NOBODY}:\n", encoding="utf-8")
    return plx_dir, etc_dir


def _start_time(pid: int) -> Optional[str]:
    """``pid``'s start time (``/proc/<pid>/stat`` field 22), None when it is not running."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    return stat.rsplit(")", 1)[-1].split()[19]


def sweep(base: Path) -> list[str]:
    """Remove the workspaces under ``base`` whose host process is gone (a host killed before
    its ``close``); returns what it removed (logged). A directory with no readable owner is
    removed once it is older than an Ask session can run."""
    from operating import runaway
    removed = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return removed
    for root in entries:
        if not root.name.startswith(PREFIX) or not root.is_dir() or root.is_symlink():
            continue
        try:
            pid, started = (root / "owner").read_text(encoding="utf-8").split()
            alive = _start_time(int(pid)) == started
        except (OSError, ValueError):
            try:
                alive = time.time() - root.stat().st_mtime < runaway.session_seconds() + 3600
            except OSError:
                continue
        if not alive:
            shutil.rmtree(root, ignore_errors=True)
            removed.append(root.name)
    if removed:
        _LOG.info(json.dumps({"ask_shell_swept": removed}))
    return removed


# ---------------------------------------------------------------------------------------------
# the broker: the sandbox's one channel, answered as the session's person

def encode_cell(value: Any) -> Any:
    """A result cell as JSON that keeps its type: Decimal and dates tagged (the client turns
    them back), bytes as base64, everything else as JSON has it."""
    if isinstance(value, decimal.Decimal):
        return {"__plx__": "decimal", "v": str(value)}
    if isinstance(value, dt.datetime):
        return {"__plx__": "datetime", "v": value.isoformat()}
    if isinstance(value, dt.date):
        return {"__plx__": "date", "v": value.isoformat()}
    if isinstance(value, dt.time):
        return {"__plx__": "time", "v": value.isoformat()}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__plx__": "bytes", "v": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (list, tuple)):
        return [encode_cell(v) for v in value]
    if isinstance(value, dict):
        return {str(k): encode_cell(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


class Broker:
    """Answers the sandbox's requests (one JSON line each, one reply line) on a Unix socket:
    ``{"op": "call", "tool": <one of BROKERED>, "args": {...}}`` runs the tool through
    ``dispatch`` (the session host's own call, as its person) and, for a plx.sql result,
    says its columns, row count, withheld cells and where it was read (standby or primary);
    ``{"op": "rows", "result": "sql://<id>", "offset": n}`` returns the next rows of a result
    this broker itself produced (another's is refused). Anything else is refused by name.
    Calls are made one at a time (the session host's call state is not shared by threads)."""

    def __init__(self, path: Path, dispatch: Callable[[str, dict[str, Any]], Any],
                 results: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None
                 ) -> None:
        self.path, self.dispatch = Path(path), dispatch
        self._results = results
        self._mine: set[str] = set()
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []   # what the sandbox read (said with each command)
        # the plx.sql results this workspace produced, as the session's tool-call events (a
        # notebook note's evidence names them, ``operator_api.notebook``)
        self.reads: list[dict[str, Any]] = []
        # the same reads whole, as plx.sql returned them (``Workspace.run`` hands each
        # command's own to the run: ``SQL_RESULTS_KEY``)
        self.results: list[dict[str, Any]] = []
        # what the workspace's reads read, sticky for the session (a later command can print
        # an earlier read's file): the relations of the reads that were the company's own,
        # and why any other was not (``lineage``)
        self._own: set[str] = set()
        self._outside: list[str] = []
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self._sock.listen(64)
        self._closed = False
        threading.Thread(target=self._serve, name="plx-ask-shell-broker", daemon=True).start()

    def close(self) -> None:
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass

    def _serve(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True,
                             name="plx-ask-shell-request").start()

    def _one(self, conn: socket.socket) -> None:
        with conn:
            buf = bytearray()
            while b"\n" not in buf:
                chunk = conn.recv(1 << 16)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > REQUEST_BYTES:
                    self._send(conn, {"ok": False, "error": "request_too_large",
                                      "detail": f"one request is at most {REQUEST_BYTES} "
                                                "bytes (host memory protection)"})
                    return
            try:
                request = json.loads(bytes(buf).split(b"\n", 1)[0])
            except ValueError:
                self._send(conn, {"ok": False, "error": "unreadable_request"})
                return
            self._send(conn, self.answer(request))

    @staticmethod
    def _send(conn: socket.socket, reply: Mapping[str, Any]) -> None:
        try:
            conn.sendall(json.dumps(reply, ensure_ascii=False, default=str).encode("utf-8")
                         + b"\n")
        except OSError:
            pass   # the command went away before its reply: nothing waits for it

    def answer(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {"ok": False, "error": "unreadable_request"}
        op = request.get("op")
        if op == "call":
            name, args = request.get("tool"), request.get("args")
            if name not in BROKERED or not isinstance(args, dict):
                return {"ok": False, "error": "unknown_tool",
                        "detail": f"the workspace reads with {', '.join(BROKERED)}"}
            with self._lock:
                return self._call(name, args)
        if op == "rows":
            with self._lock:
                return self._rows(request.get("result"), request.get("offset"))
        return {"ok": False, "error": "unknown_op"}

    def lineage(self) -> dict[str, Any]:
        """What this workspace's reads read so far (``taint.LINEAGE_KEY``): the company's own
        records only when every brokered read was a plx.sql read whose own lineage says so
        (none yet: nothing was read); any other read (another tool, a failure, a read with no
        lineage) makes it not own for the rest of the session."""
        with self._lock:
            own, outside = sorted(self._own), list(self._outside)
        return {"relations": own, "outside": outside[:20], "company_own": not outside,
                **({"outside_reads": len(outside)} if len(outside) > 20 else {})}

    def _learn(self, name: str, built: Any) -> None:
        """Keep what one brokered call read (``lineage``; the caller holds the lock)."""
        from operating.taint import LINEAGE_KEY
        said = built.get(LINEAGE_KEY) if name == "plx.sql" and isinstance(built, dict) \
            else None
        if isinstance(said, Mapping) and said.get("company_own") is True:
            self._own.update(str(r) for r in said.get("relations") or ())
            return
        outside = said.get("outside") if isinstance(said, Mapping) else None
        why = (outside[0] if isinstance(outside, list) and outside else
               said.get("unmeasured") if isinstance(said, Mapping) else None)
        self._outside.append(f"{name}: {why or 'what it read is not stated'}")

    def _call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        from operating import local_channel
        from operating import ontology_tools_sql as sqlt
        args = {k: v for k, v in args.items() if k != READS_KEY}
        if name in local_channel.SHELL_TOOLS:
            args[READS_KEY] = list(self.reads)
        try:
            built = self.dispatch(name, dict(args))
        except Exception as exc:  # noqa: BLE001 - the refusal goes back to the command, said
            self.calls.append({"tool": name, "error": type(exc).__name__})
            self._learn(name, None)
            return {"ok": False, "error": type(exc).__name__,
                    "detail": str(exc) or type(exc).__name__}
        self._learn(name, built)
        route, why = sqlt.last_route()
        if not isinstance(built, dict):
            return {"ok": False, "error": "tool_result_unreadable"}
        if "error" in built and name in ("plx.sql", "plx.source", "plx.live"):
            self.calls.append({"tool": name, "error": built.get("error")})
            return {"ok": False, "error": "refused", "detail": built["error"]}
        if name != "plx.sql" or not isinstance(built.get("result"), str):
            self.calls.append({"tool": name})
            return {"ok": True, "result": built}
        rid = built["result"].split("//", 1)[-1]
        kept = self._kept(rid)
        if kept is None:
            return {"ok": False, "error": "result_not_held",
                    "detail": f"{built['result']} is no longer held; run it again"}
        self._mine.add(rid)
        rows = kept.get("rows") or []
        meta = {k: v for k, v in built.items() if k not in ("rows", "cells_cut")}
        # plx.sql keeps every row it read (``complete`` in its kept entry is about the page an
        # answer showed); the rows are short only when its exact count says more were found
        profile = kept.get("profile") or {}
        found = profile.get("rows") if profile.get("exact") else None
        out = {"ok": True, "result": built["result"], "columns": list(kept.get("columns") or []),
               "row_count": len(rows),
               "complete": not (isinstance(found, int) and found > len(rows)),
               "withheld": kept.get("withheld") or [],
               "read_from": route, **({"primary_because": why} if route == "primary" else {}),
               "meta": meta}
        self.calls.append({"tool": name, "result": built["result"], "rows": len(rows),
                           "read_from": route, "withheld": bool(out["withheld"])})
        read = {"type": "tool_call", "name": name, "is_error": False,
                "arguments": {k: v for k, v in args.items() if k != READS_KEY},
                "result": {k: built[k] for k in ("result", "columns", "profile",
                                                 "views", "withheld", "partial",
                                                 "measure") if k in built}}
        self.reads.append(read)
        # the same read as the session's own plx.sql call would have returned it (its first
        # page of rows with their cites, its profile): the run reads it as one
        # (``SQL_RESULTS_KEY``), the model never sees it twice (``model_view``)
        self.results.append({**read, "result": {k: v for k, v in built.items()
                                                if k not in ("cells_cut",)}})
        return out

    def _kept(self, rid: str) -> Optional[Mapping[str, Any]]:
        if self._results is not None:
            return self._results(rid)
        from operating.ontology_tools_sql import RESULTS
        return RESULTS.get(rid)

    def _rows(self, result: Any, offset: Any) -> dict[str, Any]:
        rid = str(result or "").split("//", 1)[-1]
        if rid not in self._mine:
            return {"ok": False, "error": "not_yours",
                    "detail": "rows are read only from a result this workspace produced"}
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            return {"ok": False, "error": "bad_offset"}
        kept = self._kept(rid)
        if kept is None:
            return {"ok": False, "error": "result_not_held",
                    "detail": f"sql://{rid} is no longer held; run it again"}
        rows = kept.get("rows") or []
        end = min(len(rows), offset + ROWS_PER_REPLY)
        return {"ok": True, "rows": [encode_cell(list(rows[i])) for i in range(offset, end)],
                "next": end if end < len(rows) else None}


# ---------------------------------------------------------------------------------------------
# the session's workspace

class Workspace:
    """One Ask session's workspace: its small host directory (``DIR_ENV``, else the temp dir;
    0700: the broker's socket, passwd, its owner), the broker, and one sandbox kept for the
    session (started at the first command; started again, said, if it ended). Removed when
    ``close``d or the host process ends; one a killed host left is removed by the next
    workspace made under the same directory (``sweep``)."""

    def __init__(self, dispatch: Callable[[str, dict[str, Any]], Any], *,
                 base: Optional[Path] = None,
                 results: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None,
                 session_seconds: Optional[float] = None,
                 give: Optional[Callable[[list[dict[str, Any]]], Any]] = None,
                 web_root: Optional[str] = None) -> None:
        self.web_root = web_root   # the toolchain's root (``web_toolchain``); None: the host's
        base = Path(base or os.environ.get(DIR_ENV) or tempfile.gettempdir())
        base.mkdir(parents=True, exist_ok=True)
        sweep(base)
        self.root = Path(tempfile.mkdtemp(prefix=f"{PREFIX}{uuid.uuid4().hex[:8]}-", dir=base))
        (self.root / "owner").write_text(f"{os.getpid()} {_start_time(os.getpid())}",
                                         encoding="utf-8")
        self.plx_dir, self.etc_dir = _dirs(self.root)
        self.broker = Broker(self.plx_dir / "broker.sock", dispatch, results)
        if session_seconds is None:
            from operating import runaway
            session_seconds = runaway.session_seconds()
        self.session_seconds = float(session_seconds)
        # the files a command gave the person (``plx-give``), read out of the sandbox into a
        # private folder of this workspace and handed to the session's app to keep for the
        # person (``_give``); None: this host has no app session to give them to (said)
        self.give = give
        # what each path of the sandbox gave the person last (``file:<id>``): the same path
        # given again is that file's next version (``_give``), never a second file
        self._gave: dict[str, str] = {}
        self._n = 0
        self._child: Optional[subprocess.Popen] = None
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._closed = False
        import atexit
        atexit.register(self.close)

    @property
    def pid(self) -> Optional[int]:
        """The sandbox's process on the host (None when not running)."""
        child = self._child
        return child.pid if child is not None and child.poll() is None else None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop()
        self.broker.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _stop(self) -> None:
        child, self._child = self._child, None
        if child is None:
            return
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass   # already ended
        child.wait()
        for pipe in (child.stdin, child.stdout):
            try:
                pipe.close()
            except OSError:
                pass   # a broken pipe of an ended sandbox

    def _start(self) -> None:
        with _filter_fd(seccomp_program()) as fd:
            self._child = subprocess.Popen(
                argv(RUNNER, self.plx_dir, self.etc_dir, fd, self.web_root), env={},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                pass_fds=(fd,), start_new_session=True, cwd=str(self.root))
        self._buf = bytearray()

    def run(self, command: str) -> dict[str, Any]:
        """One command in this session's sandbox (see the module docstring)."""
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command: bash to run")
        ok, why = available()
        if not ok:
            raise RuntimeError(f"sandbox_unavailable: {why}")
        with self._lock:
            return self._run(command)

    def _run(self, command: str) -> dict[str, Any]:
        notes = []
        if self._child is not None and self._child.poll() is not None:
            self._stop()
            notes.append("the workspace's sandbox had ended: it was started again and the "
                         "files in /work are gone")
        if self._child is None:
            self._start()
        self._n += 1
        n = self._n
        reads_before = len(self.broker.calls)
        results_before = len(self.broker.results)
        started = time.monotonic()
        reply, stopped = None, None
        try:
            self._child.stdin.write(json.dumps({"n": n, "command": command}).encode() + b"\n")
            self._child.stdin.flush()
            reply, stopped = self._reply(started + self.session_seconds)
        except (BrokenPipeError, OSError) as exc:
            stopped = f"the workspace's sandbox ended ({type(exc).__name__})"
        if reply is None:
            self._stop()
            raise RuntimeError(f"plx.shell: {stopped}; files in /work are gone, the next "
                               "command starts a new workspace")
        if "runner_error" in reply:
            raise RuntimeError(f"plx.shell: the runner could not run it: {reply['runner_error']}")
        result: dict[str, Any] = {"exit_code": reply["exit_code"],
                                  "seconds": round(time.monotonic() - started, 2)}
        budget = SHOWN_CHARS
        for stream in ("stdout", "stderr"):
            got = reply[stream]
            text = got["head"][:budget]
            budget = max(0, budget - len(text))
            result[stream] = text
            shown = len(text.encode("utf-8"))
            if got["bytes"] > shown:
                kept = got["kept_bytes"]
                note = (f"the first {shown} of {got['bytes']} bytes are shown; "
                        + (f"all of it is in {got['file']}" if kept == got["bytes"] else
                           f"the first {kept} bytes are kept in {got['file']}" if kept else
                           "none of it is kept")
                        + (f" (one stream is kept up to {out_bytes()} bytes)"
                           if kept < got["bytes"] and not got.get("not_kept") else "")
                        + (f" ({got['not_kept']})" if got.get("not_kept") else ""))
                result[f"{stream}_kept"] = {"file": got["file"], "bytes": got["bytes"],
                                            "kept_bytes": kept, "shown_bytes": shown,
                                            "note": note}
        if reply.get("show"):
            result["shown"], images = _pictures(reply["show"])
            if images:
                result[IMAGES_KEY] = images
        if reply.get("give"):
            gave = self._give(reply["give"], started + self.session_seconds)
            pages = gave.pop(IMAGES_KEY, [])
            if pages:
                result[IMAGES_KEY] = [*result.get(IMAGES_KEY, []), *pages]
            result.update(gave)
        reads = self.broker.calls[reads_before:]
        if reads:
            result["reads"] = reads
        made = self.broker.results[results_before:]
        if made:
            result[SQL_RESULTS_KEY] = made
        if notes:
            result["notes"] = notes
        # what the workspace read so far, sticky for the session (``taint.outside_origin``)
        from operating.taint import LINEAGE_KEY
        result[LINEAGE_KEY] = self.broker.lineage()
        return result

    def _give(self, asked: list[Any], deadline: float) -> dict[str, Any]:
        """The files the command gave (``plx-give``) and the pages it asked to look at
        (``plx-look`` of a page): each read out of the sandbox whole, in pieces (the runner's
        ``read``), into a 0700 folder of this workspace's own host directory, handed to
        ``give`` (the session's app keeps each given file for the person, the same keeping
        as plx.build_file, and runs and uses each page to look at, keeping nothing) and
        removed. ``kept``: what the person got (each with its download link, shown under the
        answer); ``not_kept``: every file that was not, and why, for the model to say;
        ``looked``: each page as it ran (its screenshot as images, what it does that a page
        in the app may not, what it reported going wrong), ``not_looked`` why not."""
        refused = [f"{a.get('path') or 'a file'}: {a['why']}" for a in asked
                   if isinstance(a, Mapping) and a.get("why")]
        wanted = [a for a in asked if isinstance(a, Mapping) and not a.get("why")
                  and isinstance(a.get("path"), str) and isinstance(a.get("name"), str)]
        giving = bool(refused) or any(not a.get("look") for a in wanted)
        kept: list[Any] = []
        errors: dict[str, Any] = {}
        unseen: list[str] = []
        looked: list[Any] = []
        if wanted and self.give is None:
            for a in wanted:
                (unseen if a.get("look") else refused).append(
                    f"{a['path']}: this workspace has no app session to "
                    + ("run pages in" if a.get("look") else "give files to"))
            wanted = []
        folder = Path(tempfile.mkdtemp(prefix="give-", dir=self.root))
        os.chmod(folder, 0o700)
        try:
            files = []
            for n, item in enumerate(wanted):
                target = folder / str(n)
                why = self._read_out(item["path"], target, deadline)
                if why:
                    (unseen if item.get("look") else refused).append(f"{item['path']}: {why}")
                    continue
                older = item.get("version_of") if isinstance(item.get("version_of"), str) \
                    else self._gave.get(item["path"])
                files.append({"name": item["name"], "path": str(target),
                              "size": target.stat().st_size, "_from": item["path"],
                              **({"look": True} if item.get("look") else {}),
                              **({"version_of": older} if older and not item.get("look")
                                 else {})})
            if files:
                sent = [{k: v for k, v in f.items() if k != "_from"} for f in files]
                try:
                    got = self.give(sent)
                except Exception as exc:  # noqa: BLE001 - said to the model, never silent
                    _LOG.warning(json.dumps({"ask_shell_give_failed": type(exc).__name__}))
                    got = {"kept": [], "not_kept": "the app did not keep them "
                           f"({type(exc).__name__})"}
                if not isinstance(got, Mapping):
                    got = {"kept": [], "not_kept": "the app's answer was unreadable"}
                if got.get("ok") is False:   # the session's channel said why (not reached)
                    got = {"kept": [], "not_kept": str(got.get("message") or got.get("error")
                                                       or "the app did not answer")}
                kept = [k for k in got.get("kept") or () if isinstance(k, Mapping)]
                given = [f for f in files if not f.get("look")]
                if len(kept) == len(given):   # kept in the order given (all or none)
                    for f, k in zip(given, kept):
                        if isinstance(k.get("file_id"), str):
                            self._gave[f["_from"]] = f"file:{k['file_id']}"
                if got.get("not_kept"):
                    (refused if giving else unseen).append(str(got["not_kept"]))
                if isinstance(got.get("page_errors"), Mapping):
                    errors = dict(got["page_errors"])
                looked = [p for p in got.get("looked") or () if isinstance(p, Mapping)]
                if not looked and any(f.get("look") for f in files) and not got.get("not_kept"):
                    unseen.append("the app ran no page (it sent none back)")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        out: dict[str, Any] = {"kept": kept} if giving else {}
        if errors:   # what a page reported going wrong as it was run and used (file_build)
            out["page_errors"] = errors
        if looked:
            for p in looked:   # its screenshot, a file of the workspace (``_write_back``)
                if p.get("png"):
                    at = f"{LOOK_DIR}/{_safe_name(p.get('name'))}/page-1.png"
                    why = self._write_back(at, base64.b64decode(p["png"]), deadline)
                    p.update({"why_not_saved": why} if why else {"screenshot": at})
            said, images = _pictures([{"path": p.get("name"), "data": p.get("png"),
                                       "why": p.get("why")} for p in looked])
            out["looked"] = [{**{k: v for k, v in p.items() if k not in ("png", "why")},
                              **{k: v for k, v in one.items() if k != "picture"}}
                             for p, one in zip(looked, said)]
            if images:
                out[IMAGES_KEY] = images
        if unseen:
            out["not_looked"] = "; ".join(unseen)
        if refused:
            _LOG.warning(json.dumps({"ask_shell_not_given": len(refused)}))
            out["not_kept"] = ("Not given to the person (nothing of these reached them; say "
                               "so, never that they have it): " + "; ".join(refused))
        elif kept:
            out["note"] = ("Kept for them only: the app shows each file under your answer: "
                           "say what it holds, never its link.")
        return out

    def _write_back(self, path: str, data: bytes, deadline: float) -> str:
        """What the host drew of a page the command looked at, written into the sandbox at
        ``path`` (under ``LOOK_DIR``: the runner writes nowhere else) in pieces; why not
        ("" when written)."""
        for offset in range(0, max(len(data), 1), WRITE_BYTES):
            if self._child is None:
                return "the workspace's sandbox ended"
            try:
                self._child.stdin.write(json.dumps({
                    "write": path, "offset": offset,
                    "data": base64.b64encode(data[offset:offset + WRITE_BYTES]).decode()
                }).encode() + b"\n")
                self._child.stdin.flush()
                reply, stopped = self._reply(deadline)
            except (BrokenPipeError, OSError) as exc:
                reply, stopped = None, f"the workspace's sandbox ended ({type(exc).__name__})"
            if reply is None:
                self._stop()
                return stopped or "the workspace's sandbox ended"
            if reply.get("why"):
                return str(reply["why"])
        return ""

    def _read_out(self, path: str, target: Path, deadline: float) -> str:
        """``path`` of the sandbox copied whole to ``target`` (0600), piece by piece; why
        not ("" when copied)."""
        offset = 0
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            while True:
                if self._child is None:
                    return "the workspace's sandbox ended"
                try:
                    self._child.stdin.write(json.dumps({"read": path, "offset": offset})
                                            .encode() + b"\n")
                    self._child.stdin.flush()
                    piece, stopped = self._reply(deadline)
                except (BrokenPipeError, OSError) as exc:
                    piece, stopped = None, (f"the workspace's sandbox ended "
                                            f"({type(exc).__name__})")
                if piece is None:
                    self._stop()   # the next command starts a new workspace (said there)
                    return stopped or "the workspace's sandbox ended"
                if piece.get("why") or "data" not in piece:
                    return str(piece.get("why") or "the runner sent no data")
                data = base64.b64decode(piece["data"])
                fh.write(data)
                offset += len(data)
                if piece.get("eof"):
                    return ""

    def _reply(self, deadline: float) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        """The runner's answer line, or (None, why) at the session's runaway ceiling or when
        the sandbox ended."""
        out = self._child.stdout
        with selectors.DefaultSelector() as sel:
            sel.register(out.fileno(), selectors.EVENT_READ)
            while b"\n" not in self._buf:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None, (f"stopped at the Ask session's runaway ceiling "
                                  f"({self.session_seconds / 3600:g} h)")
                if not sel.select(min(left, 60.0)):
                    continue
                chunk = os.read(out.fileno(), 1 << 20)
                if not chunk:
                    return None, "the workspace's sandbox ended"
                self._buf += chunk
        line, _, rest = bytes(self._buf).partition(b"\n")
        self._buf = bytearray(rest)
        try:
            return json.loads(line), None
        except ValueError:
            return None, "the workspace's sandbox answered something unreadable"


# the origin the output boundary gives the text of a plx.shell result (``mcp_server_results.
# _firewall``): a read inside it comes back with every bare string so wrapped
_SHELL_ORIGIN = {"citation": "workbench://plx.shell"}


def _unshell(value: Any) -> Any:
    """A read as plx.sql returned it: each envelope the shell result's own boundary put
    round one of its bare strings (origin ``workbench://plx.shell``, nothing cut) is its
    text again; every other envelope (a source's text, a cut) stays as it was. The run
    reads it; the model never sees it (``model_view``)."""
    if isinstance(value, list):
        return [_unshell(v) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"untrusted_text", "origin"} and value["origin"] == _SHELL_ORIGIN \
            and isinstance(value["untrusted_text"], str):
        return value["untrusted_text"]
    return {k: _unshell(v) for k, v in value.items()}


def shell_reads(events: list[dict[str, Any]]) -> int:
    """Each plx.shell call's psql/plx.sql reads (``SQL_RESULTS_KEY``) put into the run as the
    session's own plx.sql calls, right after the shell call that made them (``via``: the
    shell call's seq), so every reader of the run (the answer's references, its sources,
    its cited tables, its checks) reads them as it reads plx.sql's. Returns how many."""
    out: list[dict[str, Any]] = []
    added = 0
    for event in events:
        out.append(event)
        result = event.get("result")
        if event.get("type") != "tool_call" or event.get("name") != "plx.shell" \
                or not isinstance(result, dict):
            continue
        at = len(out) - 1   # the shell call's own place in the run
        for read in result.pop(SQL_RESULTS_KEY, None) or ():
            read = _unshell(read)
            if isinstance(read, dict) and read.get("name") == "plx.sql" \
                    and isinstance(read.get("result"), dict):
                out.append({**read, "via": at})
                added += 1
    if added:
        events[:] = out
        for seq, event in enumerate(events):
            event["seq"] = seq
    return added

