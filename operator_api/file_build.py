"""``plx.build_file``: the Ask writes any file itself, with code, the way Claude makes one:
a Python program it writes runs in a sandbox over the data this answer read, makes the
file with whatever library fits (openpyxl, xlsxwriter, python-docx, python-pptx,
reportlab, matplotlib, plain HTML and JavaScript for an interactive page), and the model
sees its output rendered as images, judges it and builds again until it is right. Nothing
about the design is ours: no house style, no file types, no row or slide counts.

What is fixed is plumbing, permissions and the number rules:

* **The data** (``data``): results of this answer (``sql://<id>``), each read again whole
  as the person (``doc_tables.read_all`` over ``insights.read_sql``: their door), written
  to ``/work/data/<n>.json`` (``result``, ``about``, ``columns``, ``rows``, ``as_of``);
  ``files``: documents the person may read (``file:``, ``sharepoint://``, a mail
  attachment; ``doc_layout._opened``: their access, then the people exclusion over its
  whole text), copied to ``/work/in/`` to be read or matched exactly (styles, layout,
  formulas). The company's own logo is at ``/work/in/company-logo.<ext>`` when one is
  kept (``company_logo``): the only picture of the company a file carries.
* **The sandbox** (``run``): ``bwrap`` with its own user, mount, process, IPC and network
  namespaces (no network, no other process, no host path but the system's read-only
  libraries and ``/work``), a fresh ``/work`` per call, removed after. The program is
  ``/work/build.py``; what it writes to ``/work/out/`` is the output. Its bounds are
  plumbing, never a bound on a file's content (``limits``, generous, each set by its
  environment variable): its own transient systemd scope (MemoryMax, TasksMax; a host with
  no user systemd says so in the result and bounds memory by address space only), rlimits
  inside (address space for the program, file size, processes, CPU seconds), a sized
  ``/tmp``, all of ``/work`` watched and the run stopped past its size, a wall clock (a
  hung run), stdout and stderr to files of which only the tail is read, and a few builds
  at a time (``PLX_BUILD_SLOTS``).
* **Seeing it** (``_look``): each output rendered as the person would see it (a
  spreadsheet's every sheet whole on one page, as on screen: every row and column; any
  other office file printed by LibreOffice headless; a PDF as is; an HTML page in headless
  Chromium after its scripts ran; an image as is), its pages returned as images, a page
  larger than one image in parts (``operating.page_images``). All its pages and parts are
  rendered and counted; the model sees the pages and parts it asks for (``pages``,
  ``parts``; the first ``LOOK`` of each when it names none), at the resolution it asks
  for (``dpi``), and is told how many there are. ``plx.look`` (``look``) shows any file
  the person may read the same way, at any time: one the session built or kept, one from
  an earlier chat, an upload, a SharePoint file, a mail attachment.
* **No check of what a file says** (owner 12-08): the model computes and presents freely;
  what is fixed is the sandbox, its bounds, the pages' safety and where the logo comes from.
* **Interactive pages never leave themselves** (``page_check``: judged on what they do, never
  on strings in their source, owner 12-15): run and used in headless Chromium (every
  button, link and control) under the app's policy, every request blocked but the page
  itself and the libraries and fonts its own policy allows (fetched by the host): any
  other request, any navigation, any new window refuses it. The app empties the frame on a second load.
  What remains: a page that navigates only on input the exercise does not give (a typed value it
  never types, a long timer) gets as far as the app's frame, which loses it at its next
  load: a URL it navigated to is fetched once, carrying what the page put in it (the frame
  has no cookies and the page only the person's own data); and a page that builds an
  address under one of its own allowed library or font paths at runtime with data in its
  query sends that query to that CDN or Google (a policy matches a path, never a query:
  ``artifact_cdn``). What it reports going wrong as it runs (``page_errors``: an uncaught
  error, ``console.error``, a library that did not load) is said to the model and the page
  is not kept until a build runs clean (12-15: a dashboard with a script error reached the
  person, then a second copy "to ignore the other file"): a broken page never reaches the
  person, the model fixes it and builds again.
* **Keeping** (``keep``): the named outputs, checked, are kept for the person only
  (``instruct_files``), with their download link; an HTML page also with
  ``artifact_url``, shown in the app in a frame that runs its scripts with no network, no
  parent and no cookies (``artifact_csp``). Nothing leaves but the file to the person.

Evidence: isolated-fixture (``operator_api/tests/test_file_build.py``)."""
from __future__ import annotations

import base64
import datetime as dt
import html as htmllib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from operating import ask_shell

LOG = logging.getLogger("operator_api.file_build")
NAME = "plx.build_file"
LOOK = 4                     # pages (and parts of a page) shown when the model names none
LOOK_DPI = 100               # a printed page (its 9-10 pt labels legible when looked at)
# images one call shows the model (plumbing: the model's input per call; the rest is said
# and reachable by asking for those pages and parts)
MOST_IMAGES = 40
SHEET_DPI = 96               # a sheet as on screen (its text read in parts at full size)
OFFICE = frozenset("xlsx xlsm xls docx doc pptx ppt odt ods odp rtf csv".split())
# drawn as on screen: each sheet whole on one page (LibreOffice's SinglePageSheets)
SHEETS = frozenset("xlsx xlsm xls ods csv".split())
SHEET_FILTER = 'pdf:calc_pdf_Export:{"SinglePageSheets":{"type":"boolean","value":"true"}}'
PAGES = frozenset("html htm".split())
PICTURES = frozenset("png jpg jpeg gif webp".split())
TEXTUAL = frozenset("txt md json svg xml tsv".split())
# an interactive page as the app frames it: its own inline script and styles, embedded
# images and fonts, the pinned library versions and Google Fonts its own source names from
# the hosts Claude's own artifacts use (``artifact_cdn.sources``, owner 12-14: never a whole
# library host), nothing else fetched (no connect: its data stays in it), no form, no
# parent, its own opaque origin
_CSP = ("default-src 'none'; script-src 'unsafe-inline'{script}; "
        "style-src 'unsafe-inline'{style}; img-src data: blob:; font-src data:{font}; "
        "connect-src 'none'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'; "
        "sandbox allow-scripts")
# what a <meta> policy cannot carry (the check's browser frames nothing)
FRAMED = ("frame-ancestors 'self'; ", "; sandbox allow-scripts")


def artifact_csp(source: str) -> str:
    """The policy a page is framed under: its own pinned libraries only (module doc)."""
    from .artifact_cdn import sources
    got = sources(source)
    return _CSP.format(**{k: "".join(" " + s for s in got[k]) for k in ("script", "style",
                                                                         "font")})


def check_csp(source: str) -> str:
    """The same policy for the copy run and drawn in the sandbox, as a ``<meta>`` policy
    (``FRAMED`` left out), its libraries answered by the host (``page_check``,
    ``artifact_cdn.within``)."""
    policy = artifact_csp(source)
    for directive in FRAMED:
        policy = policy.replace(directive, "")
    return policy


ARTIFACT_CSP = artifact_csp("")   # a page that names no library
# every response that serves an artifact page or its one-time view: the browser resolves no
# name the page hints at (a dns-prefetch/preconnect hint leaks data in a host name even
# where the policy blocks the request itself; review 12-15)
NO_PREFETCH = {"X-DNS-Prefetch-Control": "off"}

# an interactive page's runtime, told as Anthropic describes its own artifacts' (Claude Code
# docs, "Share session output as artifacts": Page constraints): one self-contained page,
# libraries from the allowed hosts at a fixed version, typefaces from Google Fonts,
# everything else inline (``artifact_cdn``)
PAGE_LINE = (
    "An HTML page is one self-contained file the app shows beside the answer, as Claude's "
    "artifacts are: anything HTML, CSS and JavaScript can do. It can load libraries, such "
    "as React or a charting package, from cdnjs.cloudflare.com, cdn.jsdelivr.net, "
    "unpkg.com, cdn.tailwindcss.com, code.jquery.com and cdn.plot.ly, each one file of a "
    "full fixed version (unpkg.com/react@18.3.1/umd/react.production.min.js, "
    "cdn.tailwindcss.com/3.4.16), and typefaces from Google Fonts; everything else is "
    "inline: its data embedded, images as data: URIs. It is run and used before it is kept: "
    "a script error or a console error it reports is said to you and the page is not kept "
    "until a build of it runs clean; it is refused too if it requests anything else, "
    "navigates or opens a window. A page that shows figures is read for what they say: "
    "its first screen states the finding the figures support, in words a reader can act "
    "on; a figure shown for reading is given at the precision the reader needs ($12.8M), "
    "its exact value a table or a hover away; labels read level; and it is one page that "
    "scrolls, with a section index when it is long, unless tabs earn their place. "
    "Anthropic's frontend-design skill, which Claude reads before writing a page, is at the "
    "end of this description (plx.skill has it and its files; theme-factory where a theme "
    "fits).")
# Anthropic's frontend-design skill as vendored (``operating/file_skills``, unchanged): given with
# every page build's description, so the page is designed with the same guidance Claude reads
# (12-16: a page made without reading it led with a label, where the 12-15 page and Claude's
# led with the finding). Guidance offered, never enforced: nothing is checked or held back.
def _skill_body(skill: str) -> str:
    from operating.ask_shell import SKILLS_DIR
    text = (SKILLS_DIR / skill / "SKILL.md").read_text(encoding="utf-8")
    return re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S).strip()


# at the very end of the description, after every parameter (12-16: given in the middle, before
# "keep:", it pushed keep out of view and 2 of 2 page builds were never kept)
PAGE_SKILL = ("\n\n<frontend-design>\n" + _skill_body("frontend-design")
              + "\n</frontend-design>")
# Claude's own way of making a file, offered and never enforced (owner 12-08: the model decides;
# no step is forced and nothing is held back): the skill for the kind of file, a look at what it
# made as the person will see it, a judgment call carried into the file, the company's logo on
# what goes out in its name. Said where files are made (plx.build_file); a process, never a style.
KEEP_LINE = (
    "As Claude does, read Anthropic's skill for the kind of file with plx.skill before you make "
    "it (xlsx for a workbook or a CSV, docx, pptx, pdf, frontend-design for a page), and look "
    "at what you made as the person will see it before you hand it over: every page, sheet or "
    "slide and every part of it (pages, parts; plx.look; plx-look in the shell), fixing what "
    "looks wrong. A judgment call its figures rest on is in the file too, with its "
    "alternatives and their effect, as the answer says it. A document that goes out in the "
    "company's name (a quote, an invoice, a letter, a deck for a customer) normally carries "
    "the company's real logo, /work/in/company-logo.<ext> when one is kept, unless you have a "
    "reason to leave it off: your judgment, said if you do. ")
# what the workspace can build a page with, said as it is on this host (``spec``): where
# plx.shell binds the offline web toolchain (``ask_shell.web_toolchain``), the stack
# web-artifacts-builder's scripts set up (shadcn/ui's theme tokens carry light and dark
# values); elsewhere, that they cannot run. A capability, never how a page should look.
PAGE_NO_PACKAGES = (" The shell has no network, so scripts that install packages "
                    "(web-artifacts-builder's) cannot run there.")
PAGE_PACKAGES = (" A page can also be a React app with Tailwind CSS and shadcn/ui components "
                 "(their theme tokens have light and dark values), Recharts, d3 and motion, "
                 "built and bundled into one file in plx.shell with web-artifacts-builder's "
                 "scripts, which run there offline (" + ask_shell.WEB_AT + "/README.md lists "
                 "the packages).")

SPEC: dict[str, Any] = {
    "name": NAME,
    "description": (
        "Make any file by writing the program that makes it, as you would yourself: you "
        "design it for its content and its reader (there is no house style or template); "
        "plx.skill has Anthropic's public skills for each kind of file. Python "
        "3 with openpyxl, xlsxwriter, python-docx, python-pptx, reportlab, matplotlib, "
        "Pillow and the standard library, or an HTML page with its own JavaScript (an "
        "interactive dashboard, a sortable or filterable table, a small tool). code: the "
        "program; it runs in a sandbox with no network, in /work. data: ids of results of "
        "this answer (sql://<id>): each is read again whole and written to "
        "/work/data/<n>.json (n in the order given) as {result, about, columns, rows, "
        "as_of}; embed what a page needs from them when you build it. files: handles of "
        "documents to read or match exactly (file:<id>, sharepoint://, a mail "
        "attachment), copied to /work/in/<name>; the company's logo, when one is kept, is "
        "/work/in/company-logo.<ext>. Write what you make to /work/out/. The result lists "
        "each output with its pages rendered as images as the person sees them (a "
        "spreadsheet: each sheet whole, as on screen, in parts when larger than one "
        "image; pages, parts: which to see; dpi: sharper or smaller; you are told how many "
        "there are): look at it and build again until it is right; plx.look shows any "
        "kept file again. A file made here keeps its program and the data it read, the way "
        "an artifact keeps its source: to change one (asked in this chat or a later one: "
        "\"make freight $120\"), call with edit: its file:<id> alone to read its program, "
        "then with edit and changes: [{old, new}] (each old exactly once in the program) or "
        "code (the whole program again), and keep it under the same name: it becomes that "
        "file's next version and everything you did not change stays as it was (its data "
        "is as it was read then; give data to add this answer's reads). To change any "
        "other file (theirs, or one with no program kept), give it in files, edit "
        "/work/in/<name> with the library that keeps its formatting and keep the result: "
        "the original is never changed. " + KEEP_LINE + PAGE_LINE + PAGE_NO_PACKAGES + " keep: the "
        "output names to give the person, once it is right; an HTML page is shown to them "
        "in the app. A file you already made in the plx.shell workspace is given from "
        "there as it is (plx-give <file>), never built again here." + PAGE_SKILL),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "code": {"type": "string"},
            "edit": {"type": "string"},
            "changes": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["old", "new"],
                "properties": {"old": {"type": "string"}, "new": {"type": "string"}}}},
            "data": {"type": "array", "items": {"type": "string"}},
            "files": {"type": "array", "items": {"type": "string"}},
            "pages": {"type": "array", "items": {"type": "integer", "minimum": 1}},
            "parts": {"type": "array", "items": {"type": "integer", "minimum": 1}},
            "dpi": {"type": "integer", "minimum": 30, "maximum": 300},
            "keep": {"type": "array", "items": {"type": "string"}}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}


def spec() -> dict[str, Any]:
    """``SPEC`` as this host can make pages: where plx.shell is offered with the offline web
    toolchain bound, the page line says what it builds with (``PAGE_PACKAGES``)."""
    if ask_shell.available()[0] and ask_shell.web_toolchain()[0]:
        return {**SPEC, "description": SPEC["description"].replace(PAGE_NO_PACKAGES,
                                                                   PAGE_PACKAGES)}
    return SPEC


def seconds() -> float:
    raw = os.environ.get("PLX_BUILD_SECONDS") or "900"
    try:
        return max(30.0, float(raw))
    except ValueError:
        LOG.warning("PLX_BUILD_SECONDS unreadable (%r): 900 s", raw[:40])
        return 900.0


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _safe(name: str) -> str:
    """A file name as written into /work (no folder, no leading dot)."""
    base = re.sub(r"[^A-Za-z0-9 ._()-]", "_", str(name).replace("/", "_").replace("\\", "_"))
    return base.lstrip(". ") or "file"


# ---- the sandbox ----------------------------------------------------------------------------

def _system_binds() -> list[str]:
    """The host's system read-only, as the sandbox sees it (a merged-/usr host's /bin and
    /lib are links into /usr)."""
    out: list[str] = []
    for path in ("/usr", "/etc/fonts", "/etc/alternatives", "/etc/libreoffice",
                 "/var/cache/fontconfig"):
        if os.path.isdir(path):
            out += ["--ro-bind", path, path]
    for path in ("/bin", "/sbin", "/lib", "/lib64", "/lib32"):
        if os.path.islink(path):
            out += ["--symlink", os.readlink(path), path]
        elif os.path.isdir(path):
            out += ["--ro-bind", path, path]
    return out


def _gib(name: str, default: float) -> int:
    raw = os.environ.get(name) or ""
    try:
        return int(float(raw) * (1 << 30)) if raw else int(default * (1 << 30))
    except ValueError:
        LOG.warning("%s unreadable (%r): %s GiB", name, raw[:40], default)
        return int(default * (1 << 30))


# The sandbox's own bounds (plumbing so several builds can't take the server down, never a
# bound on what a file holds; generous, each named by its environment variable): memory and
# tasks of the run's scope, the program's address space, one file's size, processes, CPU
# seconds, its /tmp and all of /work.
def limits() -> dict[str, int]:
    return {"memory": _gib("PLX_BUILD_MEMORY_GIB", 12), "address": _gib("PLX_BUILD_AS_GIB", 24),
            "file": _gib("PLX_BUILD_FILE_GIB", 8), "tmp": _gib("PLX_BUILD_TMP_GIB", 4),
            "work": _gib("PLX_BUILD_WORK_GIB", 24),
            "tasks": int(os.environ.get("PLX_BUILD_TASKS") or 4096)}


_SLOTS = threading.BoundedSemaphore(max(2, int(os.environ.get("PLX_BUILD_SLOTS") or
                                              max(2, (os.cpu_count() or 4) // 4))))
_SCOPE: list[Optional[bool]] = [None]


def _scope() -> bool:
    """Whether runs can go in their own transient systemd scope (a user manager here)."""
    if _SCOPE[0] is None:
        try:
            ok = subprocess.run(["systemd-run", "--user", "--scope", "-q", "true"],
                                capture_output=True, timeout=20).returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if not ok:
            LOG.warning("no user systemd scope for builds: memory bounded by rlimits only")
        _SCOPE[0] = ok
    return bool(_SCOPE[0])


@dataclass
class Ran:
    """A sandboxed run: its exit code, the tails of its output (read from capped files,
    never held whole) and why it was stopped, if it was."""
    returncode: int
    stdout: str
    stderr: str
    stopped: str = ""


def _tail(fh: Any, most: int = 8000) -> str:
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    fh.seek(max(0, size - most))
    text = fh.read().decode("utf-8", "replace")
    return (f"[the last {most:,} of {size:,} bytes]\n" if size > most else "") + text


def _size(root: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(root):
        for f in files:
            try:
                total += os.lstat(os.path.join(base, f)).st_blocks * 512
            except OSError:
                pass
    return total


def run(work: Path, argv: Sequence[str], *, extra: Sequence[str] = (),
        timeout: Optional[float] = None, address_space: bool = True,
        pass_fds: Sequence[int] = (), started: Any = None) -> Ran:
    """``argv`` in a sandbox over ``work`` (module doc), in its own scope with its bounds
    (``limits``); ``extra``: more read-only host folders (a Python environment, a browser);
    ``address_space``: bound the program's address space (a browser reserves more than it
    uses: its scope's memory bounds it instead); ``started()`` runs once it is running.
    FileNotFoundError when bwrap is missing."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise FileNotFoundError("bwrap")
    lim = limits()
    wall = timeout or seconds()
    # the namespaces the API service may make (its RestrictNamespaces: user, mnt, pid, ipc, net)
    cmd = [*ask_shell.LAUNCH, bwrap, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-net",
           "--die-with-parent", "--new-session",
           *_system_binds()]
    for path in extra:
        if path and os.path.isdir(path) and not path.startswith("/usr/"):
            cmd += ["--ro-bind", path, path]
    cmd += ["--proc", "/proc", "--dev", "/dev", "--size", str(lim["tmp"]), "--tmpfs", "/tmp",
            "--bind", str(work), "/work", "--chdir", "/work", "--clearenv",
            "--setenv", "HOME", "/work/.home", "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "MPLBACKEND", "Agg",
            "--setenv", "MPLCONFIGDIR", "/work/.home/mpl", "--setenv", "TMPDIR", "/tmp", "--",
            "prlimit", f"--fsize={lim['file']}", f"--nproc={lim['tasks']}",
            f"--cpu={int(wall) + 60}",
            *([f"--as={lim['address']}"] if address_space else []), "--", *argv]
    if _scope():
        cmd = ["systemd-run", "--user", "--scope", "-q", "--collect",
               "-p", f"MemoryMax={lim['memory']}", "-p", "MemorySwapMax=0",
               "-p", f"TasksMax={lim['tasks']}", "--", *cmd]
    (work / ".home").mkdir(exist_ok=True)
    with _SLOTS, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                start_new_session=True, pass_fds=tuple(pass_fds))
        if started is not None:
            started()
        stopped, end, looked = "", time.monotonic() + wall, 0.0
        while proc.poll() is None:
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if now > end:
                stopped = f"still running after {wall:.0f} s (a hung run)"
            elif now - looked > 2:
                looked = now
                if _size(work) > lim["work"]:
                    stopped = (f"it wrote more than {lim['work'] / (1 << 30):.0f} GiB to "
                               "/work (PLX_BUILD_WORK_GIB)")
            if stopped:
                try:
                    os.killpg(proc.pid, 9)
                except OSError:
                    pass
                proc.wait()
        return Ran(proc.returncode, _tail(out), _tail(err), stopped)


def _python() -> tuple[str, str]:
    """The interpreter the program runs with (this server's, with its libraries) and the
    environment folder to bind."""
    exe = os.environ.get("PLX_BUILD_PYTHON") or sys.executable
    return exe, str(Path(exe).parent.parent)   # its environment (a venv's own folder)


# ---- seeing it ------------------------------------------------------------------------------

def _chromium() -> Optional[str]:
    """The headless browser that renders a page (``html_print.chromium``: one lookup)."""
    from operating import html_print
    return html_print.chromium()


def _browser_dir(chrome: str) -> str:
    real = Path(chrome).resolve()
    return str(real.parent) if not str(real).startswith("/usr/") else ""


def rendered_page(work: Path, name: str
                  ) -> tuple[Optional[bytes], str, list[str], list[str]]:
    """(a screenshot PNG, why not, what it does that a page in the app may not, what it
    reported going wrong as it ran) for an HTML output: run and used in headless Chromium in
    the sandbox under the app's policy (``page_check``: what it does, never strings in it). A page that could not be run and used is never
    kept: whether it leaves itself is not known. Its errors (an uncaught error,
    ``console.error``, a library that did not load) are said to the model and hold it back
    too (module doc: a broken page never reaches the person)."""
    from . import page_check
    problems: list[str] = []
    chrome = _chromium()
    if chrome is None:
        return None, "no headless browser on this server", problems + [
            "it could not be run and used here, so it is not kept (no headless browser)"], []
    got = page_check.exercise(work, name, run, chrome, _browser_dir(chrome))
    if got.get("why"):
        LOG.warning("artifact not exercised: %s", got["why"][:300])
        return None, got["why"], problems + [f"it could not be run and used here, so it is "
                                             f"not kept ({got['why'][:160]})"], []
    errors = got.get("errors") or []
    broken = [f"it reported an error as it ran, so it is not kept until it runs clean "
              f"(fix it and build again): {e}" for e in errors]
    return got.get("png"), "", problems + got["problems"] + broken, errors


def _drawing(work: Path, name: str) -> tuple[Optional[bytes], str]:
    """An SVG output drawn as a PNG (as a browser shows it as an image: nothing it holds
    runs or loads) by headless Chromium in the sandbox."""
    chrome = _chromium()
    if chrome is None:
        return None, "no headless browser on this server"
    view = work / "render" / (name + ".view.html")
    view.write_text("<html><body style='margin:0;background:#fff'><img src=\"/work/out/"
                    + htmllib.escape(name) + "\"></body></html>", "utf-8")
    shot = work / "render" / (name + ".png")
    try:
        run(work, [chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
                   "--hide-scrollbars", "--user-data-dir=/work/.home/chrome",
                   "--window-size=1400,900", f"--screenshot=/work/render/{shot.name}",
                   f"file:///work/render/{view.name}"], extra=[_browser_dir(chrome)],
            timeout=120, address_space=False)
    except (subprocess.SubprocessError, OSError) as err:
        return None, f"the browser did not run ({type(err).__name__})"
    return (shot.read_bytes(), "") if shot.is_file() else (None, "the drawing could not be shown")


def _logo_png(work: Path) -> None:
    """The SVG logo drawn as ``/work/in/company-logo.png`` (1,200 px wide, its own
    proportions) by headless Chromium in the sandbox; left out, logged, when it can't be."""
    chrome = _chromium()
    svg = (work / "in" / "company-logo.svg").read_text("utf-8", "replace")
    m = re.search(r'viewBox="\s*[-\d.]+[ ,]+[-\d.]+[ ,]+([\d.]+)[ ,]+([\d.]+)', svg)
    if chrome is None or m is None:
        LOG.info("logo png not drawn (%s)", "no browser" if chrome is None else "no viewBox")
        return
    w, h = 1200, max(1, round(1200 * float(m.group(2)) / float(m.group(1))))
    page = work / "render" / "logo.html"
    page.write_text("<html><body style='margin:0;background:transparent'><img src="
                    f"'/work/in/company-logo.svg' style='width:{w}px;height:{h}px;display:block'>"
                    "</body></html>", "utf-8")
    try:
        run(work, [chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
                   "--default-background-color=00000000", "--hide-scrollbars",
                   "--user-data-dir=/work/.home/chrome", f"--window-size={w},{h}",
                   "--screenshot=/work/in/company-logo.png", f"file://{page.as_posix().replace(str(work), '/work')}"],
            extra=[_browser_dir(chrome)], timeout=120, address_space=False)
    except (subprocess.SubprocessError, OSError) as err:
        LOG.warning("logo png not drawn: %s", type(err).__name__)


def _pdf_of(work: Path, name: str) -> tuple[Optional[Path], str]:
    """An office output printed to PDF by LibreOffice headless in the sandbox; a spreadsheet
    with each sheet whole on one page (``SHEET_FILTER``), as it is seen on screen."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice is None:
        return None, "LibreOffice is not installed on this server"
    try:
        got = run(work, [soffice, "--headless", "--norestore", "--nolockcheck",
                         "-env:UserInstallation=file:///work/.home/lo", "--convert-to",
                         SHEET_FILTER if _ext(name) in SHEETS else "pdf",
                         "--outdir", "/work/render", f"/work/out/{name}"],
                  extra=[str(Path(soffice).resolve().parent.parent)], timeout=300,
                  address_space=False)
    except (subprocess.SubprocessError, OSError) as err:
        return None, f"LibreOffice did not run ({type(err).__name__})"
    pdf = work / "render" / (name.rsplit(".", 1)[0] + ".pdf")
    if got.returncode != 0 or not pdf.is_file():
        return None, "LibreOffice could not open it: " + (got.stopped or got.stderr[-300:])
    return pdf, ""


# the filter LibreOffice saves a recalculated workbook with, by its extension
RECALC_FILTER = {"xlsx": "xlsx:Calc MS Excel 2007 XML", "xlsm": "xlsm:Calc MS Excel 2007 VBA XML"}


def recalculated(work: Path, name: str) -> tuple[Optional[bytes], str]:
    """The workbook ``/work/out/<name>`` with every formula's value stored, when some formula
    carries none (openpyxl writes formulas without values: Excel calculates them on opening,
    but the app's viewer, SharePoint's and Outlook's previews show blanks). Both steps run in
    the sandbox: ``operating.xlsx_grid --uncached`` reads its sheets as a stream, then
    LibreOffice calculates and saves it again (``RECALC_FILTER``). (bytes, ""): recalculated;
    (None, ""): nothing to calculate; (None, why): it could not be (said by the caller)."""
    from operating import xlsx_grid
    if _ext(name) not in RECALC_FILTER:
        return None, ""
    shutil.copyfile(xlsx_grid.__file__, work / "xlsx_grid.py")
    exe, env_dir = _python()
    try:
        probe = run(work, [exe, "-I", "/work/xlsx_grid.py", "--uncached", f"/work/out/{name}"],
                    extra=[env_dir], timeout=300)
    except (subprocess.SubprocessError, OSError) as err:
        return None, f"its formulas were not checked ({type(err).__name__})"
    if probe.returncode == 0:
        return None, ""
    if probe.returncode != 3:
        return None, "its formulas were not checked: " + (probe.stopped or probe.stderr[-300:])
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice is None:
        return None, "its formulas carry no values and LibreOffice is not installed here"
    (work / "recalc").mkdir(exist_ok=True)
    try:
        got = run(work, [soffice, "--headless", "--norestore", "--nolockcheck",
                         "-env:UserInstallation=file:///work/.home/lo", "--convert-to",
                         RECALC_FILTER[_ext(name)], "--outdir", "/work/recalc",
                         f"/work/out/{name}"],
                  extra=[str(Path(soffice).resolve().parent.parent)], timeout=300,
                  address_space=False)
    except (subprocess.SubprocessError, OSError) as err:
        return None, f"LibreOffice did not run ({type(err).__name__})"
    out = work / "recalc" / name
    if got.returncode != 0 or not out.is_file():
        return None, "LibreOffice could not calculate it: " + (got.stopped or got.stderr[-300:])
    return out.read_bytes(), ""


def _dpi(name: str, asked: Optional[int]) -> int:
    return asked or (SHEET_DPI if _ext(name) in SHEETS else LOOK_DPI)


@dataclass
class Drawn:
    """An output as drawn: a PDF in the work folder (its pages drawn part by part when
    shown, ``_shown``), or pictures (a page's screenshot, a drawing, an image)."""
    pdf: Optional[Path] = None
    pictures: Sequence[bytes] = ()


_SIZE = re.compile(r"^Page\s+(\d+)\s+size:\s+([\d.]+)\s+x\s+([\d.]+)\s+pts", re.M)


def _sizes(work: Path, pdf: Path) -> list[tuple[float, float]]:
    """Each page's size in points (poppler's pdfinfo, in the sandbox)."""
    info = work / "render" / "pages.txt"
    got = run(work, ["sh", "-c", 'pdfinfo -f 1 -l 2147483647 "$1" > /work/render/pages.txt',
                     "sh", "/work/" + pdf.relative_to(work).as_posix()], timeout=120)
    if got.returncode != 0 or not info.is_file():
        raise RuntimeError("pdfinfo: " + (got.stopped or got.stderr[-300:]))
    return [(float(w), float(h)) for _n, w, h in _SIZE.findall(info.read_text("utf-8", "replace"))]


def _part(work: Path, pdf: Path, page: int, dpi: int, box: tuple[int, int, int, int]
          ) -> tuple[Optional[bytes], str]:
    """One part of a page (``box``: x, y, width, height in pixels at ``dpi``) drawn by
    pdftoppm in the sandbox: only that part is ever drawn, so a page of any size costs one
    part's memory."""
    out = work / "render" / "part.png"
    out.unlink(missing_ok=True)
    x, y, w, h = box
    got = run(work, ["pdftoppm", "-r", str(dpi), "-f", str(page), "-l", str(page),
                     "-x", str(x), "-y", str(y), "-W", str(w), "-H", str(h), "-png",
                     "-singlefile", "/work/" + pdf.relative_to(work).as_posix(),
                     "/work/render/part"], timeout=120)
    if got.returncode != 0 or not out.is_file():
        return None, "pdftoppm: " + (got.stopped or got.stderr[-200:] or f"exit {got.returncode}")
    return out.read_bytes(), ""


def _shown(work: Path, name: str, drawn: Drawn, pages: Sequence[int], parts: Sequence[int],
           dpi: Optional[int], images: list[dict[str, str]]) -> dict[str, Any]:
    """The pages (and parts) of one rendered output the model asked for (the first ``LOOK``
    of each when it named none), appended to ``images`` up to ``MOST_IMAGES`` a call (the
    rest said, each reachable by asking for it); what to say of them. A PDF page is drawn
    part by part at the asked resolution (``_part``); a picture is cut by ``page_images``."""
    from operating import page_images
    tile = page_images.TILE
    if drawn.pdf is not None:
        sizes = _sizes(work, drawn.pdf)
        dpi = _dpi(name, dpi)
    count = len(sizes) if drawn.pdf is not None else len(drawn.pictures)
    want = [p for p in pages if 1 <= p <= count] or list(range(1, min(LOOK, count) + 1))
    said: dict[str, Any] = {"pages": count, "shown_pages": want}
    split, missed, held = {}, [], []
    asked = list(parts) or list(range(1, page_images.LOOK + 1))
    for p in want:
        shown: list[int] = []
        if drawn.pdf is not None:
            w_pt, h_pt = sizes[p - 1]
            wpx, hpx = max(1, round(w_pt * dpi / 72)), max(1, round(h_pt * dpi / 72))
            grid = (-(-hpx // tile), -(-wpx // tile))
            for n in asked:
                if n > grid[0] * grid[1]:
                    continue
                if len(images) >= MOST_IMAGES:
                    held.append(f"page {p} part {n}")
                    continue
                r, c = divmod(n - 1, grid[1])
                x, y = c * tile, r * tile
                png, why = _part(work, drawn.pdf, p, dpi,
                                 (x, y, min(tile, wpx - x), min(tile, hpx - y)))
                got = page_images.parts(png) if png else page_images.Parts(why=why)
                images.extend(got.blocks)
                if got.blocks:
                    shown.append(n)
                if got.why:
                    missed.append(f"page {p} part {n}: {got.why}")
        else:
            room = max(0, MOST_IMAGES - len(images))
            got = page_images.parts(drawn.pictures[p - 1], asked[:room] if room else [0])
            grid = got.grid
            images.extend(got.blocks)
            shown = [n for n in asked[:room] if n <= got.count]
            held += [f"page {p} part {n}" for n in asked[room:] if n <= got.count]
            if got.why:
                missed.append(f"page {p}: {got.why}")
        if grid[0] * grid[1] > 1:
            split[str(p)] = {"parts": grid[0] * grid[1], "rows_by_columns": list(grid),
                             "shown": shown}
    if split:
        said["parts"] = split   # a page larger than one image, in reading order
    if missed:
        said["not_shown"] = missed
    if held:
        said["held_back"] = (f"{len(held)} more asked for ({', '.join(held[:20])}"
                             f"{' ...' if len(held) > 20 else ''}): one call shows at most "
                             f"{MOST_IMAGES} images; ask for them in another call")
    return said


# ---- the data ------------------------------------------------------------------------------

class Unread(ValueError):
    """A result's rows can't be read whole again as the person (why, in words)."""


@dataclass
class Source:
    """One result of the answer as a build reads it: in plain words what it read
    (``about``), its columns, the rows the answer saw and, when that was part of them,
    ``fetch`` to read every row again as the person (``all_rows``)."""
    rid: str
    about: str
    columns: list[str]
    rows: list[list[Any]]
    as_of: Optional[str] = None
    complete: bool = True
    fetch: Optional[Callable[[], tuple[list[str], list[list[Any]]]]] = None
    total: Optional[int] = None     # every row the result has, when known

    def all_rows(self) -> list[list[Any]]:
        """Every row of the result (read whole once, when the answer saw part of it)."""
        if not self.complete:
            if self.fetch is None:
                raise Unread("only part of its rows were read and they cannot be read again")
            columns, rows = self.fetch()
            if [str(c) for c in columns] != [str(c) for c in self.columns]:
                raise Unread("read again, its columns changed")
            self.rows, self.complete = [list(r) for r in rows], True
        return self.rows


def _read_time(got: Mapping[str, Any]) -> Optional[str]:
    """When a result's rows were read: the read's own time (``data_as_of``: the standby's
    replay time or the primary's now), else the tables' build stamp."""
    read = got.get("data_as_of")
    if isinstance(read, Mapping) and read.get("as_of"):
        return str(read["as_of"])
    if isinstance(read, str) and read:
        return read
    built = got.get("as_of")
    return str(built) if isinstance(built, str) and built else None


def sources_from_events(events: Sequence[Mapping[str, Any]],
                        read_all: Callable[[str], Mapping[str, Any]]) -> dict[str, Source]:
    """The answer's ``plx.sql`` (and document table) results by id: what each read, its
    columns, the rows the answer saw, as of when; ``read_all(statement)`` reads every row
    again as the person (``doc_tables.read_all`` through their door) when the answer saw
    only part of them."""
    from operator_api import ask_refs
    from operator_api.simple_ask import _cell_text, _worked
    out: dict[str, Source] = {}
    for event in events:
        for got in ask_refs.results_of(event):
            rid = str(got["result"])
            if not rid.startswith(("sql://", "doc://")):
                continue
            cols = [_cell_text(c) or "" for c in got.get("columns") or ()]
            shown: dict[int, list[Any]] = {}
            for row in got.get("rows") or ():
                m = re.search(r"#row=([0-9]+)$", str(row.get("cite") or "")) \
                    if isinstance(row, Mapping) else None
                if m and isinstance(row.get("cells"), list):
                    shown[int(m.group(1))] = [ask_refs._plain(c) for c in row["cells"]]
            src = out.get(rid)
            if src is not None:   # another page of the same result: its rows in order
                for i in sorted(shown):
                    if i == len(src.rows):
                        src.rows.append(shown[i])
                if src.total is not None:
                    src.complete = len(src.rows) >= src.total
                continue
            rows = [shown[i] for i in sorted(shown)]
            if rid.startswith("doc://"):
                # a table read from a document (an invoice PDF, a spreadsheet), as read
                total = got.get("row_count")
                total = total if isinstance(total, int) else None
                out[rid] = Source(rid, _cell_text(got.get("name")) or "a document", cols,
                                  rows, None, total is not None and len(rows) >= total,
                                  total=total)
                continue
            query, _ = _worked(event, got)
            profile = got.get("profile") if isinstance(got.get("profile"), Mapping) else {}
            total = profile.get("rows") if isinstance(profile.get("rows"), int) else None
            views = [str(v) for v in got.get("views") or ()]
            # the rows seen from the first on, in order (a gap: the rest are read again)
            rows = [shown[i] for n, i in enumerate(sorted(shown)) if i == n]

            def fetch(q: Optional[str] = query
                      ) -> tuple[list[str], list[list[Any]]]:
                if not q:
                    raise Unread("its statement is not known, so its rows cannot be read "
                                 "again")
                whole = read_all(q)
                return ([str(c) for c in whole.get("columns") or ()],
                        [list(r) for r in whole.get("rows") or ()])
            out[rid] = Source(rid, ", ".join(v.replace("_", " ") for v in views)
                              or "business records", cols, rows, _read_time(got),
                              total is not None and len(rows) >= total, fetch, total)
    return out


# ---- the checks -----------------------------------------------------------------------------

def _cell(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


# ---- a made file's source: its program and the data it read ---------------------------------
#
# Like an artifact, a file made here keeps what made it (12-15 owner: "a made document such as a
# quote can be edited after it's made, the way Claude's artifacts are"): the program, the data
# files it read (as read then, by its reader), the documents it was given (handles, opened again
# through the reader's own door on an edit) and its name. An edit changes the program in place
# (``apply_changes``: each old text exactly once, as an artifact update) and runs it again: the
# result is the same file's next version, and every part not changed stays as it was. The source
# is kept sealed in the one store with the file's own item (its working state, an envelope keyed
# by the file's id), for the item's owner only: a person a file is shared with sees the file,
# never its program or data.

SOURCE_SCHEMA = "plx-made-source/v1"
_FILE_HANDLE = re.compile(r"file:(f_[0-9a-f]{24})")


def _store_of(backend: Any) -> Any:
    uploads = getattr(backend, "_uploads", None)
    desk = uploads() if callable(uploads) else None
    return getattr(desk, "store", None)


def keep_source(backend: Any, reader: Any, row: Mapping[str, Any], work: Path, name: str,
                source: Mapping[str, Any]) -> str:
    """Keep the source of the file ``row`` kept (``_keep``); "" when kept, else why not (said
    with the file, logged): nothing else is ever overwritten."""
    import io
    import zipfile
    store = _store_of(backend)
    item_id, file_id = row.get("item_id"), row.get("file_id")
    if store is None or not item_id or not file_id:
        return "this server keeps no programs with files"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps({
            "schema": SOURCE_SCHEMA, "name": name, "files": list(source.get("files") or ()),
            "data": list(source.get("data") or ())}, default=str, ensure_ascii=False))
        z.writestr("build.py", str(source.get("program") or ""))
        for p in sorted((work / "data").glob("*.json")):
            z.write(p, f"data/{p.name}")
    packed = base64.b64encode(buf.getvalue()).decode("ascii")
    try:
        item = store.get(str(item_id))
        if item is None or item.get("origin") != "ask":
            return "the file is not an Ask file of the store"
        with store.locked(f"made-source:{item_id}"):
            raw = store.state(str(item_id))
            held = json.loads(raw) if raw else {"schema": SOURCE_SCHEMA, "sources": {}}
            if not isinstance(held, dict) or held.get("schema") != SOURCE_SCHEMA:
                LOG.warning("made source not kept: the item holds other working state")
                return "the file's item holds other working state"
            held.setdefault("sources", {})[str(file_id)] = packed
            store.put_state(str(item_id), json.dumps(held).encode("utf-8"))
    except Exception as err:  # noqa: BLE001 - said with the file, logged, never silent
        LOG.warning("made source not kept: %s", type(err).__name__)
        return f"its program could not be kept ({type(err).__name__})"
    return ""


def source_of(backend: Any, reader: Any, handle: Any
              ) -> tuple[Optional[dict[str, Any]], str]:
    """The kept source of one of ``reader``'s own made files (``file:<id>``): its program, name,
    the documents it was given, what each data file held and their bytes; or (None, why)."""
    import io
    import zipfile
    m = _FILE_HANDLE.fullmatch(str(handle or "").strip())
    if not m:
        return None, "edit is a file you made here (file:f_...)."
    store = _store_of(backend)
    item = store.file_item((reader.key,), m.group(1)) if store is not None else None
    if item is None:
        return None, f"{handle} is no file you made here."
    try:
        raw = store.state(str(item["id"]))
        held = json.loads(raw) if raw else {}
        packed = (held.get("sources") or {}).get(m.group(1)) \
            if isinstance(held, dict) and held.get("schema") == SOURCE_SCHEMA else None
        if packed is None:
            return None, (f"No program is kept for {handle} (made in the workspace, or before "
                          "programs were kept): change it by giving it in files and editing "
                          "/work/in/<name>, or make it again.")
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(packed))) as z:
            manifest = json.loads(z.read("manifest.json"))
            program = z.read("build.py").decode("utf-8")
            data = [z.read(n) for n in sorted(
                (n for n in z.namelist() if n.startswith("data/")),
                key=lambda n: int(re.sub(r"\D", "", n) or 0))]
    except Exception as err:  # noqa: BLE001 - a damaged source is said, never half-read
        LOG.warning("made source unreadable: %s", type(err).__name__)
        return None, f"The program kept for {handle} could not be read ({type(err).__name__})."
    return {"handle": f"file:{m.group(1)}", "name": str(manifest.get("name") or "file"),
            "program": program, "files": list(manifest.get("files") or ()),
            "data": list(manifest.get("data") or ()), "data_bytes": data}, ""


def apply_changes(program: str, changes: Any) -> tuple[Optional[str], str]:
    """``program`` with each change's ``old`` text (found exactly once) replaced by ``new``,
    in order; or (None, why) naming the change that does not apply (nothing half-applied)."""
    if not isinstance(changes, list) or not changes:
        return None, "changes: [{old, new}], each old as written in the program."
    for n, c in enumerate(changes, 1):
        old = c.get("old") if isinstance(c, Mapping) else None
        new = c.get("new") if isinstance(c, Mapping) else None
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            return None, f"change {n}: old and new are text, old not empty."
        found = program.count(old)
        if found != 1:
            return None, (f"change {n}: its old text occurs {found} times in the program; "
                          "quote it exactly, with enough around it to occur once.")
        program = program.replace(old, new)
    return program, ""


def call(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """One build (module doc): its outputs, what each shows, any problem, and with
    ``keep`` the kept files; or ``{"refused": why}``."""
    from operator_api import ask_refs, company_logo, doc_layout, doc_tables
    from operator_api.insights import Refused, read_sql
    seen = args.get(ask_refs.SESSION_RESULTS)
    if not isinstance(seen, list):
        return {"refused": "A file is built from this answer's own reads: none are here."}
    code = args.get("code")
    lists, why = _lists(args, ("data", "files", "keep", "pages", "parts"))
    if why:
        return {"refused": why}
    kept_src: Optional[dict[str, Any]] = None   # the program and data of the file edited
    if args.get("edit") is not None:
        kept_src, why = source_of(backend, reader, args.get("edit"))
        if kept_src is None:
            return {"refused": why}
        if code is None and args.get("changes") is None:
            # its program to read, as an artifact's source is read before it is changed
            return {"edit": kept_src["handle"], "name": kept_src["name"],
                    "program": kept_src["program"], "data": kept_src["data"],
                    "files": kept_src["files"],
                    "note": "Change only what was asked: edit with changes [{old, new}] (or "
                            "code) and keep it under the same name."}
        if args.get("changes") is not None:
            if code is not None:
                return {"refused": "Give changes or code, not both."}
            code, why = apply_changes(kept_src["program"], args.get("changes"))
            if code is None:
                return {"refused": why}
    elif args.get("changes") is not None:
        return {"refused": "changes edit a file's kept program: name the file in edit."}
    if not isinstance(code, str) or not code.strip():
        return {"refused": "code is the program that makes the file."}
    guard_of = getattr(backend, "_instruct_guard", None)
    guard = guard_of() if callable(guard_of) else None
    if guard is None:
        return {"refused": "Files can't be made right now (the people list is not loaded); "
                "nothing was made."}

    def read_all(statement: str) -> Mapping[str, Any]:
        try:
            return doc_tables.read_all(lambda q: read_sql(backend, reader, q), statement)
        except doc_tables.TableRefused as why:
            raise Unread(f"its rows can't be read whole: {why}") from None
        except Refused as why:
            raise Unread(f"its rows can't be read: {why.message}") from None
    every = sources_from_events(seen, read_all)
    missing = [r for r in lists["data"] if r not in every]
    if missing:
        return {"refused": ", ".join(missing) + " is no result of this answer: read it with "
                "plx.sql first."}
    sources = [every[r] for r in lists["data"]]
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plx-build-", dir=root) as tmp:
        work = Path(tmp)
        for sub in ("data", "in", "out", "render"):
            (work / sub).mkdir()
        # an edited file's data first, as it was read when it was made; then this answer's
        held = list((kept_src or {}).get("data_bytes") or ())
        data_about = list((kept_src or {}).get("data") or ())
        for n, raw in enumerate(held):
            (work / "data" / f"{n}.json").write_bytes(raw)
        for n, s in enumerate(sources, len(held)):
            try:
                rows = s.all_rows()
            except Unread as why:
                return {"refused": f"The data can't be read: {s.rid}: {why}"}
            (work / "data" / f"{n}.json").write_text(json.dumps({
                "result": s.rid, "about": s.about, "columns": list(s.columns),
                "rows": [[_cell(c) for c in r] for r in rows], "as_of": s.as_of},
                default=str, ensure_ascii=False), "utf-8")
            data_about.append({"n": n, "result": s.rid, "about": s.about, "as_of": s.as_of})
        logo = company_logo.load(getattr(backend, "state_dir", None))
        if logo:
            ext = {"image/svg+xml": "svg", "image/png": "png", "image/jpeg": "jpg",
                   "image/webp": "webp"}[logo["mime"]]
            (work / "in" / f"company-logo.{ext}").write_bytes(
                base64.b64decode(logo["data_uri"].split(",", 1)[1]))
            if ext == "svg":
                _logo_png(work)   # for a library that places pictures, not drawings
        given: dict[str, str] = {}   # a file's name in /work/in -> its handle
        inputs = list(dict.fromkeys([*((kept_src or {}).get("files") or ()), *lists["files"]]))
        for handle in inputs:
            try:
                name, data = doc_layout._opened(backend, reader, handle)
            except doc_layout.Unopened as why:
                return {"refused": f"{handle}: {why}"}
            (work / "in" / _safe(name)).write_bytes(data)
            given[_safe(name)] = handle
        (work / "build.py").write_text(code, "utf-8")
        exe, env_dir = _python()
        try:
            ran = run(work, [exe, "-I", "/work/build.py"], extra=[env_dir])
        except FileNotFoundError:
            return {"refused": "The sandbox (bubblewrap) is not installed on this server: "
                    "nothing was made; say so.", "status": "failed"}
        if ran.stopped:
            return {"refused": f"The program was stopped: {ran.stopped}; nothing was made.",
                    "stderr": ran.stderr}
        if ran.returncode != 0 and ran.stderr.startswith("bwrap:"):
            LOG.warning("build sandbox did not start: %s", ran.stderr[:300])
            return {"refused": "The sandbox could not start on this server ("
                    + ran.stderr.strip()[:300] + "): nothing ran and nothing was made; say "
                    "so.", "status": "failed"}
        out: dict[str, Any] = {"exit": ran.returncode, "stdout": ran.stdout,
                               "stderr": ran.stderr, "outputs": []}
        if not _scope():
            out["bounds"] = "this server has no user systemd: the run's memory was bounded " \
                            "by its address space only"
        images: list[dict[str, str]] = []
        made = sorted(p.name for p in (work / "out").iterdir()
                      if p.is_file() and not p.is_symlink())
        problems_of: dict[str, list[str]] = {}
        for name in made:
            info, why = _look(work, name, lists["pages"], lists["parts"], args.get("dpi"),
                              images)
            # what an interactive page does that a page in the app may not (security, not a
            # check of what the file says: the model computes and presents freely)
            problems_of[name] = [f"{name}: {p}" for p in info.pop("page_problems", [])]
            out["outputs"].append({
                "name": name, "size": (work / "out" / name).stat().st_size,
                **info,
                **({"not_rendered": why} if why else {}),
                **({"problems": problems_of[name]} if problems_of[name] else {})})
        if not made:
            out["note"] = "The program wrote nothing to /work/out/."
        elif not lists["keep"]:
            # what this call gave the person, said as it is (12-16: 3 of 3 late-PO dashboards
            # were built and looked at but never kept, while each answer said the page was beside
            # it): a report, never a hold; the model decides when it is right to keep
            out["given"] = ("nothing yet: these outputs are only in /work/out; keep: [their "
                            "names] gives them to the person")
        if lists["keep"]:
            older = dict(given)
            if kept_src is not None:   # kept under its own name: the edited file's next version
                older.setdefault(_safe(kept_src["name"]), kept_src["handle"])
            out.update(_keep(backend, reader, work, lists["keep"], made, problems_of, guard,
                             older, source={"program": code, "data": data_about,
                                            "files": inputs}))
        if images:
            out["_image_blocks"] = images
        return out


def _lists(args: Mapping[str, Any], keys: Sequence[str]) -> tuple[dict[str, list], str]:
    """The list arguments (page and part numbers, else names or ids), or why not; a dpi
    that is not a whole number from 30 to 300 is refused too."""
    lists = {}
    for key in keys:
        got = args.get(key) or []
        kind = int if key in ("pages", "parts") else str
        if not isinstance(got, list) or not all(isinstance(x, kind) and not isinstance(
                x, bool) for x in got):
            return {}, f"{key} is a list of " + ("numbers." if kind is int else "names or ids.")
        lists[key] = got
    dpi = args.get("dpi")
    if dpi is not None and (not isinstance(dpi, int) or isinstance(dpi, bool)
                            or not 30 <= dpi <= 300):
        return {}, "dpi is a whole number from 30 to 300."
    return lists, ""


def _look(work: Path, name: str, pages: Sequence[int], parts: Sequence[int],
          dpi: Optional[int], images: list[dict[str, str]]) -> tuple[dict[str, Any], str]:
    """(what to say of it, with what ``_shown`` says of its pages; why it was not rendered),
    the pages and parts asked for appended to ``images``."""
    ext = _ext(name)
    path = work / "out" / name
    info: dict[str, Any] = {}
    try:
        if ext in OFFICE:
            pdf, why = _pdf_of(work, name)
            drawn = Drawn(pdf=pdf)
        elif ext == "pdf":
            drawn, why = Drawn(pdf=path), ""
        elif ext in PAGES:
            png, why, bad, errors = rendered_page(work, name)
            info = {"artifact": True, **({"page_problems": bad} if bad else {}),
                    **({"page_errors": errors} if errors else {})}
            drawn = Drawn(pictures=[png] if png else [])
        elif ext in PICTURES:
            drawn, why = Drawn(pictures=[path.read_bytes()]), ""
        elif ext == "svg":
            png, why = _drawing(work, name)
            drawn = Drawn(pictures=[png] if png else [])
        else:
            drawn, why = Drawn(), ""
        if drawn.pdf is None and not drawn.pictures:
            return {**info, "pages": 0}, why
        return {**info, **_shown(work, name, drawn, pages, parts, dpi, images)}, why
    except Exception as err:  # noqa: BLE001 - said in the result, never a silent blank
        LOG.warning("output %s not rendered: %s", ext, type(err).__name__)
        if ext in PAGES:   # an interactive page not run and used is never kept
            return {"artifact": True, "pages": 0, "page_problems": [
                f"it could not be run and used here ({type(err).__name__})"]}, \
                f"not rendered here ({type(err).__name__})"
        return {"pages": 0}, f"not rendered here ({type(err).__name__})"


LOOK_NAME = "plx.look"
LOOK_SPEC: dict[str, Any] = {
    "name": LOOK_NAME,
    "description": (
        "See a file as the person sees it, as images: one you built or kept (file:<id>, in "
        "this chat or an earlier one), one they uploaded or point to (file:<id>, "
        "sharepoint://, a mail attachment). A spreadsheet: each sheet whole on one page, as "
        "on screen (every row and column), in parts when larger than one image; any other "
        "office file printed; a PDF; an HTML page after its scripts ran; a picture as is. "
        "pages: which pages (a spreadsheet's sheets, in order) to see; parts: which parts "
        "of each (reading order: row bands by column bands); the first 4 of each when none "
        "are named; you are told how many there are. dpi: sharper (a detail) or smaller (a "
        "whole page at a glance)."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["file"],
        "properties": {
            "file": {"type": "string", "minLength": 1},
            "pages": {"type": "array", "items": {"type": "integer", "minimum": 1}},
            "parts": {"type": "array", "items": {"type": "integer", "minimum": 1}},
            "dpi": {"type": "integer", "minimum": 30, "maximum": 300}}},
    "annotations": {"readOnlyHint": True},
}


def look(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """``plx.look``: the file ``args["file"]``, opened through the person's own door
    (``doc_layout._opened``: what plx.read_document may read for them), rendered in the
    sandbox (``_look``) and shown as images; or ``{"refused": why}``."""
    from operator_api import doc_layout
    unknown = set(args) - set(LOOK_SPEC["inputSchema"]["properties"])
    if unknown:
        return {"refused": "unknown argument: " + ", ".join(sorted(unknown))}
    handle = args.get("file")
    if not isinstance(handle, str) or not handle.strip():
        return {"refused": "file is the file's handle (file:<id>, sharepoint://, a mail "
                "attachment)."}
    lists, why = _lists(args, ("pages", "parts"))
    if why:
        return {"refused": why}
    try:
        name, data = doc_layout._opened(backend, reader, handle.strip(), text=False)
    except doc_layout.Unopened as err:
        return {"refused": f"{handle}: {err}"}
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plx-look-", dir=root) as tmp:
        work = Path(tmp)
        for sub in ("out", "render", "in"):
            (work / sub).mkdir()
        shown = _safe(name)
        (work / "out" / shown).write_bytes(data)
        images: list[dict[str, str]] = []
        info, why = _look(work, shown, lists["pages"], lists["parts"], args.get("dpi"), images)
        out: dict[str, Any] = {"file": handle, "name": name,
                               **{k: v for k, v in info.items() if k != "artifact"}}
        if why:
            out["not_rendered"] = why
        if images:
            out["_image_blocks"] = images
        return out


def named_people(name: str, data: bytes, address: "re.Pattern[str]") -> list[str]:
    """The addresses a kept file names, read from its text as any document is read
    (``doc_read``: a Word, PowerPoint or Excel file is a compressed package, so its raw bytes
    hide them), its raw text as well (a page, a CSV); a file that can't be read as a
    document is said in the log and scanned as text."""
    from operating import doc_read
    texts = [data.decode("utf-8", "ignore")]
    try:
        texts.append(doc_read.read(name, data, ocr=False).text or "")
    except doc_read.Unread as why:
        if _ext(name) in OFFICE or _ext(name) == "pdf":
            LOG.warning("kept file's people read from its raw bytes only: %s", str(why)[:200])
    return sorted({a.lower() for t in texts for a in address.findall(t)})


def _keep(backend: Any, reader: Any, work: Path, keep: Sequence[str], made: Sequence[str],
          problems_of: Mapping[str, list[str]], guard: Any,
          given: Mapping[str, str] = {},
          source: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The named outputs kept for the person, once each passed the checks, each a new file
    (nothing given is ever changed); one kept under the name of a file given in ``files``
    is that file's new version (``version_of``: its handle), which the answer shows in the
    older one's place, the older one kept."""
    from .feedback import _ADDRESS, clean
    unknown = [k for k in keep if k not in made]
    if unknown:
        return {"kept": [], "not_kept": f"{', '.join(unknown)}: no such output in /work/out/"}
    held = [p for k in keep for p in problems_of.get(k, [])]
    if held:
        return {"kept": [], "not_kept": "Nothing was kept: fix each problem and build again: "
                + "; ".join(held)}
    kept = []
    for name in keep:
        data = (work / "out" / name).read_bytes()
        # a workbook's formulas kept with their values, so every preview shows the numbers
        calc, uncalc = recalculated(work, name)
        if calc is not None:
            data = calc
        elif uncalc:
            LOG.warning("kept workbook not recalculated: %s", uncalc[:300])
        kind = re.sub(r"[^a-z0-9]", "", _ext(name))[:12] or "bin"
        shown = clean(name, guard, 200) or name
        people = named_people(name, data, _ADDRESS)
        row = backend._uploads().prepare(reader.key, name=shown, kind=kind, data=data,
                                         target=None, people=people)
        item = {"file_id": row["file_id"], "name": shown, "kind": kind, "size": row["size"],
                "download_url": f"/api/instruct/files/{row['file_id']}"}
        if kind in PAGES:
            item["artifact_url"] = f"/api/instruct/files/{row['file_id']}/artifact.html"
        if name in given:
            item["version_of"] = given[name]
        if source is not None:   # its program and data, for an edit later (``keep_source``)
            why = keep_source(backend, reader, row, work, name, source)
            if why:
                item["program_not_kept"] = why
        if uncalc:
            item["formulas"] = (f"Kept with its formulas' values not stored ({uncalc[:200]}): "
                                "Excel calculates them on opening; a preview may show blanks. "
                                "Say so.")
        kept.append(item)
    return {"kept": kept, "note": "Kept for them only: the app shows each file (and an HTML "
            "page itself) under your answer: say what it holds, never its link."}


GUIDE_NAME = "plx.skill"
# Anthropic's public file skills, read on demand as Claude reads them (``operating/file_skills``)
from operating.ask_shell import SKILLS_AT, SKILLS_DIR as SKILLS   # noqa: E402


def _front(skill: str) -> str:
    """A skill's own description (its SKILL.md front matter), as Claude is shown it."""
    text = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
    m = re.search(r"^description:\s*(.+)$", text, re.M)
    return m.group(1).strip() if m else ""


def skill_names() -> list[str]:
    return sorted(p.parent.name for p in SKILLS.glob("*/SKILL.md"))


GUIDE_SPEC: dict[str, Any] = {
    "name": GUIDE_NAME,
    "description": (
        "Anthropic's public skills for making files, as Claude uses them: read a skill's "
        "SKILL.md before making that kind of file, and any file it points to (file: its path "
        f"inside the skill). The same files are at {SKILLS_AT}/<skill>/ in the shell, with "
        "their scripts. Skills: " + "; ".join(f"{n}: {_front(n)}" for n in skill_names())),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["skill"],
        "properties": {"skill": {"type": "string", "enum": skill_names()},
                       "file": {"type": "string"}}},
    "annotations": {"readOnlyHint": True},
}


def guide(args: Mapping[str, Any]) -> dict[str, Any]:
    """``plx.skill``: a skill's SKILL.md, or a file inside it (``file``); ``{"refused": why}``
    for another skill or a path outside it (never answered with another file)."""
    name = args.get("skill")
    if not isinstance(name, str) or name not in skill_names():
        return {"refused": f"No skill {name!r}: the skills are {', '.join(skill_names())}."}
    rel = args.get("file") or "SKILL.md"
    root = (SKILLS / name).resolve()
    target = (root / str(rel)).resolve() if isinstance(rel, str) else root
    if not isinstance(rel, str) or root not in target.parents or not target.is_file():
        files = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
        return {"refused": f"No file {rel!r} in {name}: its files are {', '.join(files)}."}
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return {"refused": f"{rel} is not text: run it from {SKILLS_AT}/{name}/ in the shell."}
    return {"skill": name, "file": str(target.relative_to(root)), "text": text}


GIVE_NAME = "plx.give_files"   # ``operating.local_channel.GIVE_TOOL`` (asserted equal)
GIVE_SPEC: dict[str, Any] = {
    "name": GIVE_NAME,
    "description": (
        "The files a command of the Ask's workspace gave the person (plx-give), each read "
        "out of the sandbox into a private file of the session's host: kept for the person "
        "as plx.build_file keeps a file; a page it asked to look at (look: plx-look) is run "
        "and used as a page given is, and shown, never kept. Reached from the workspace "
        "only."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["files"],
        "properties": {"files": {"type": "array", "items": {
            "type": "object", "required": ["name", "path"],
            "properties": {"name": {"type": "string"}, "path": {"type": "string"},
                           "size": {"type": "integer"}, "look": {"type": "boolean"},
                           "version_of": {"type": "string"}}}}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}


FETCH_NAME = "plx.file"   # in ``operating.local_channel.SHELL_TOOLS`` (asserted equal)
FETCH_PIECE = 4 << 20       # bytes of a file one reply carries (protocol memory, not a bound)
FETCH_SPEC: dict[str, Any] = {
    "name": FETCH_NAME,
    "description": (
        "A file the person may read (file:<id> the Ask made in this chat or an earlier one, "
        "an upload, sharepoint://, a mail attachment), its bytes for the workspace "
        "(``plx-file``), read piece by piece from offset. Reached from the workspace only."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["file"],
        "properties": {"file": {"type": "string", "minLength": 1},
                       "offset": {"type": "integer", "minimum": 0}}},
    "annotations": {"readOnlyHint": True},
}


def fetch(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """``plx.file`` (``FETCH_SPEC``): one piece (``FETCH_PIECE`` bytes from ``offset``) of
    the file ``args["file"]``, opened through the person's own door exactly as plx.look
    opens it (``doc_layout._opened``): its name, whole size, the piece (base64) and whether
    it is the last; or ``{"refused": why}``. The workspace copies it into /work to read,
    edit and give back as that file's next version (``give``'s ``version_of``)."""
    from operator_api import doc_layout
    unknown = set(args) - set(FETCH_SPEC["inputSchema"]["properties"])
    handle, offset = args.get("file"), args.get("offset", 0)
    if unknown:
        return {"refused": "unknown argument: " + ", ".join(sorted(unknown))}
    if not isinstance(handle, str) or not handle.strip():
        return {"refused": "file is the file's handle (file:<id>, sharepoint://, a mail "
                "attachment)."}
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return {"refused": "offset is a whole number from 0."}
    try:
        name, data = doc_layout._opened(backend, reader, handle.strip(), text=False)
    except doc_layout.Unopened as err:
        return {"refused": f"{handle}: {err}"}
    piece = data[offset:offset + FETCH_PIECE]
    return {"file": handle.strip(), "name": name, "size": len(data), "offset": offset,
            "data": base64.b64encode(piece).decode("ascii"),
            "eof": offset + len(piece) >= len(data)}


def _chat_documents(backend: Any, reader: Any, conversation: Optional[str]
                    ) -> list[Mapping[str, Any]]:
    """Every file the answers of ``reader``'s chat ``conversation`` showed, oldest answer
    first, read from the work log (``_sp_chat_details``: the reader's own). A backend with
    no work log has none, said in the log."""
    details = getattr(backend, "_sp_chat_details", None)
    if not conversation or not callable(details):
        if conversation:
            LOG.warning("chat files not listed: this backend keeps no work log")
        return []
    made: list[Mapping[str, Any]] = []
    for detail in reversed(details(reader, f"chat:{conversation}")):   # oldest first
        docs = detail.get("documents")
        made += [d for d in docs if isinstance(d, Mapping)] if isinstance(docs, list) else []
    return made


def chat_versions(backend: Any, reader: Any, conversation: Optional[str]
                  ) -> dict[str, list[dict[str, Any]]]:
    """Each file the chat's earlier answers showed, by its download link: its whole version
    chain as the answer recorded it, oldest first and ending with the file itself
    (download link, name, size, a page's frame). A later turn's new version of that file
    keeps the chain (12-15: an edit of a page's second version lost its first)."""
    chains: dict[str, list[dict[str, Any]]] = {}
    for d in _chat_documents(backend, reader, conversation):
        url = str(d.get("download_url") or "")
        if not re.fullmatch(r"/api/instruct/files/f_[0-9a-f]{24}", url):
            continue
        chain = [{k: v[k] for k in ("download_url", "artifact_url", "name", "size")
                  if v.get(k) is not None}
                 for v in [*(d.get("versions") or ()), d] if isinstance(v, Mapping)]
        if len(chain) > len(chains.get(url, ())):
            chains[url] = chain
    return chains


def chat_files(backend: Any, reader: Any, conversation: Optional[str]) -> list[dict[str, Any]]:
    """The files the Ask made earlier in ``reader``'s chat ``conversation``, oldest first,
    each once at its latest version (a later version, ``AskDocument.versions``, takes the
    older one's place): name, kind, size and handle (``file:<id>``), read from every answer
    of the chat in the work log (``_sp_chat_details``: the reader's own, page by page). A
    backend with no work log has none, said in the log."""
    made = _chat_documents(backend, reader, conversation)
    older = {str(v.get("download_url")) for d in made for v in d.get("versions") or ()
             if isinstance(v, Mapping)}
    out: dict[str, dict[str, Any]] = {}
    for d in made:
        url = str(d.get("download_url") or "")
        file_id = url.rsplit("/", 1)[-1]
        if url in older or not re.fullmatch(r"/api/instruct/files/f_[0-9a-f]{24}", url):
            continue
        out.pop(url, None)
        out[url] = {"name": str(d.get("name") or "file"), "kind": str(d.get("kind") or ""),
                    "size": d.get("size"), "file": f"file:{file_id}"}
    return list(out.values())


def chat_files_line(files: Sequence[Mapping[str, Any]]) -> list[str]:
    """What a turn is told of the files made earlier in its chat (``chat_files``): each with
    its handle, and how to see, copy and edit one (a fix is its next version)."""
    if not files:
        return []
    return ["Files you made earlier in this chat (each its latest version): " + "; ".join(
        f"{f['name']} ({f['file']})" for f in files) + ". plx.look shows one. To change "
        "one plx.build_file made, call plx.build_file with edit: <file:id> (it reads the "
        "program that made it, then changes only what is asked, as its next version); in "
        "the workspace `plx-file <file:id>` copies any of them into /work/files/ to read or "
        "edit, and plx-give of the edited copy keeps it as that file's next version, never a "
        "second file."]


def _private_file(path: Any) -> str:
    """Why ``path`` is not a file the session's host read out of its workspace for this
    process ("" when it is): an absolute path to a regular file (no link) of this user, in
    a folder of this user no one else may enter."""
    import stat
    if not isinstance(path, str) or not os.path.isabs(path):
        return "not an absolute path"
    try:
        st, parent = os.lstat(path), os.lstat(os.path.dirname(path))
    except OSError:
        return "no such file"
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() \
            or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        return "not a private file of the session's host"
    return ""


def give(backend: Any, reader: Any, args: Mapping[str, Any],
         seen: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """``plx.give_files`` (``GIVE_SPEC``): the files a workspace command gave the person,
    kept for ``reader`` only exactly as a built file is (``_keep``: an interactive page
    run and used first and refused on its problems, a workbook's formulas kept with their
    values, the people it names recorded with it): ``{"kept": [...]}`` with each file's
    download link, or ``not_kept`` saying why nothing was kept; each page it asked to look
    at (``look``) run and used, never kept: ``{"looked": [...]}`` (``looked_page``). A file
    given as the next version of one of the person's files (``version_of``: its
    ``file:<id>``, which the person may open, ``doc_layout._opened``) is kept as a new file
    that names it (``version_of``): the answer shows it in the older one's place, the
    older one kept as its earlier version; one they may not open is refused, nothing kept."""
    files = args.get("files") if isinstance(args, Mapping) else None
    unknown = set(args or {}) - set(GIVE_SPEC["inputSchema"]["properties"])
    if unknown or not isinstance(files, list) or not files or not all(
            isinstance(f, Mapping) and isinstance(f.get("name"), str)
            and isinstance(f.get("path"), str) for f in files):
        return {"kept": [], "not_kept": "files: the given files' names and paths"}
    bad = [f"{f['name']}: {why}" for f in files for why in [_private_file(f["path"])] if why]
    bad += [f"{f['name']}: {why}" for f in files if f.get("version_of") is not None
            for why in [_older_version(backend, reader, f["version_of"])] if why]
    if bad:
        return {"kept": [], "not_kept": "nothing was kept: " + "; ".join(bad)}
    looked = [looked_page(f) for f in files if f.get("look") is True]
    files = [f for f in files if f.get("look") is not True]
    if not files:
        return {"looked": looked}
    got = _give(backend, reader, files)
    return {**got, "looked": looked} if looked else got


def _older_version(backend: Any, reader: Any, handle: Any) -> str:
    """Why ``handle`` is not a file a given file may be the next version of ("" when it
    is): one of the files the Ask made (``file:<id>``) that ``reader`` may open."""
    from operator_api import doc_layout
    if not isinstance(handle, str) or not re.fullmatch(r"file:f_[0-9a-f]{24}", handle):
        return "version_of is a file the Ask made (file:f_...)"
    try:
        doc_layout._opened(backend, reader, handle, text=False)
    except doc_layout.Unopened as why:
        return f"not a version of {handle}: {why}"
    return ""


def looked_page(f: Mapping[str, Any]) -> dict[str, Any]:
    """A page the workspace asked to look at (``plx-look``), run and used exactly as a page
    given is (``rendered_page``) and kept nowhere: its name, its screenshot (``png``, base64),
    what it does that a page in the app may not (``problems``: it would not be kept), what it
    reported going wrong (``page_errors``), or why it was not run (``why``)."""
    name = _safe(f["name"])
    if _ext(name) not in PAGES:
        return {"name": name, "why": "only an HTML page is run here"}
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plx-look-", dir=root) as tmp:
        work = Path(tmp)
        for sub in ("in", "out", "render"):
            (work / sub).mkdir()
        shutil.copyfile(f["path"], work / "out" / name)
        try:
            png, why, problems, errors = rendered_page(work, name)
        except Exception as err:  # noqa: BLE001 - said to the model, never a silent blank
            LOG.warning("page not looked at: %s", type(err).__name__)
            return {"name": name, "why": f"it could not be run here ({type(err).__name__})"}
    return {"name": name, **({"png": base64.b64encode(png).decode()} if png else {}),
            **({"why": why} if why else {}), **({"problems": problems} if problems else {}),
            **({"page_errors": errors} if errors else {})}


def _give(backend: Any, reader: Any, files: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The given files kept (``give``)."""
    names = [_safe(f["name"]) for f in files]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        return {"kept": [], "not_kept": "nothing was kept: two files are named "
                + ", ".join(twice) + ": give each its own name"}
    guard_of = getattr(backend, "_instruct_guard", None)
    guard = guard_of() if callable(guard_of) else None
    if guard is None:
        return {"kept": [], "not_kept": "files can't be kept right now (the people list is "
                "not loaded); nothing was kept"}
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plx-give-", dir=root) as tmp:
        work = Path(tmp)
        for sub in ("in", "out", "render"):
            (work / sub).mkdir()
        for f, name in zip(files, names):
            shutil.copyfile(f["path"], work / "out" / name)
        problems_of: dict[str, list[str]] = {}
        errors_of: dict[str, list[str]] = {}
        for name in names:
            problems_of[name] = []
            if _ext(name) in PAGES:   # a page is run and used before it is kept
                info, _why = _look(work, name, [], [], None, [])
                problems_of[name] = [f"{name}: {p}" for p in info.get("page_problems", [])]
                if info.get("page_errors"):
                    errors_of[name] = info["page_errors"]
        older = {n: f["version_of"] for f, n in zip(files, names) if f.get("version_of")}
        got = _keep(backend, reader, work, names, names, problems_of, guard, older)
    return {"kept": got.get("kept") or [],
            **({"not_kept": got["not_kept"]} if got.get("not_kept") else {}),
            **({"page_errors": errors_of} if errors_of else {})}


__all__ = ["ARTIFACT_CSP", "NO_PREFETCH", "FETCH_NAME", "FETCH_SPEC", "GIVE_NAME", "GIVE_SPEC", "GUIDE_NAME",
           "GUIDE_SPEC", "LOOK_NAME", "LOOK_SPEC", "NAME", "PAGE_LINE", "SPEC", "call", "spec",
           "check_csp", "fetch", "give", "guide",
           "look", "looked_page", "run"]
