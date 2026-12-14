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
* **Interactive pages never leave themselves** (``page_check``): refused on their source's
  forms that navigate or run strings as code, then run and used in headless Chromium (every
  button, link and control) with every request blocked: any request but the page itself,
  any navigation, any new window refuses it. The app empties the frame on a second load.
  What remains: a page whose navigation the static forms miss (built from pieces at
  runtime) and that only fires on input the exercise does not give (a typed value it
  never types, a long timer) gets as far as the app's frame, which loses it at its next
  load: a URL it navigated to is fetched once, carrying what the page put in it (the frame
  has no cookies and the page only the person's own data).
* **Keeping** (``keep``): the named outputs, checked, are kept for the person only
  (``instruct_files``), with their download link; an HTML page also with
  ``artifact_url``, shown in the app in a frame that runs its scripts with no network, no
  parent and no cookies (``ARTIFACT_CSP``). Nothing leaves but the file to the person.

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
from typing import Any, Mapping, Optional, Sequence

from operating import ask_shell

LOG = logging.getLogger("operator_api.file_build")
NAME = "plx.build_file"
LOOK = 4                     # pages (and parts of a page) shown when the model names none
LOOK_DPI = 70                # a printed page
# images one call shows the model (plumbing: the model's input per call; the rest is said
# and reachable by asking for those pages and parts)
MOST_IMAGES = 40
SHEET_DPI = 96               # a sheet as on screen (its text read in parts at full size)
OFFICE = frozenset("xlsx xlsm xls docx doc pptx ppt odt ods odp rtf".split())
# drawn as on screen: each sheet whole on one page (LibreOffice's SinglePageSheets)
SHEETS = frozenset("xlsx xlsm xls ods".split())
SHEET_FILTER = 'pdf:calc_pdf_Export:{"SinglePageSheets":{"type":"boolean","value":"true"}}'
PAGES = frozenset("html htm".split())
PICTURES = frozenset("png jpg jpeg gif webp".split())
TEXTUAL = frozenset("csv txt md json svg xml tsv".split())
# an interactive page as the app frames it: its own inline script and styles, embedded
# images and fonts, nothing fetched, no form, no parent, its own opaque origin
ARTIFACT_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "img-src data: blob:; font-src data:; connect-src 'none'; "
                "frame-ancestors 'self'; base-uri 'none'; form-action 'none'; "
                "sandbox allow-scripts")

SPEC: dict[str, Any] = {
    "name": NAME,
    "description": (
        "Make any file by writing the program that makes it, as you would yourself: Python "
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
        "kept file again. To change a file (theirs, or one made before, in this chat or "
        "an earlier one), give it in files, edit /work/in/<name> with the library that "
        "keeps its formatting and keep the result under a new name: the original is "
        "never changed. An "
        "HTML page is run and used before it is kept and is refused if it requests "
        "anything, navigates or opens a window: embed everything it needs. keep: the "
        "output names to give the person, once it is right; an HTML page is shown to them "
        "in the app. A file you already made in the plx.shell workspace is given from "
        "there as it is (plx-give <file>), never built again here."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["code"],
        "properties": {
            "code": {"type": "string"},
            "data": {"type": "array", "items": {"type": "string"}},
            "files": {"type": "array", "items": {"type": "string"}},
            "pages": {"type": "array", "items": {"type": "integer", "minimum": 1}},
            "parts": {"type": "array", "items": {"type": "integer", "minimum": 1}},
            "dpi": {"type": "integer", "minimum": 30, "maximum": 300},
            "keep": {"type": "array", "items": {"type": "string"}}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}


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
    from operating import report_pdf
    return report_pdf._chromium()


def _browser_dir(chrome: str) -> str:
    real = Path(chrome).resolve()
    return str(real.parent) if not str(real).startswith("/usr/") else ""


def rendered_page(work: Path, name: str) -> tuple[Optional[bytes], str, list[str]]:
    """(a screenshot PNG, why not, what it does that a page in the app may not) for an HTML
    output: its source read for the forms that navigate or run strings as code, then run
    and used in headless Chromium in the sandbox under the app's policy (``page_check``).
    A page that could not be run and used is never kept: whether it leaves itself is not
    known."""
    from . import page_check
    problems = page_check.static_problems((work / "out" / name).read_text("utf-8", "replace"))
    chrome = _chromium()
    if chrome is None:
        return None, "no headless browser on this server", problems + [
            "it could not be run and used here, so it is not kept (no headless browser)"]
    got = page_check.exercise(work, name, run, chrome, _browser_dir(chrome),
                              ARTIFACT_CSP.split("; sandbox")[0])
    if got.get("why"):
        LOG.warning("artifact not exercised: %s", got["why"][:300])
        return None, got["why"], problems + [f"it could not be run and used here, so it is "
                                             f"not kept ({got['why'][:160]})"]
    return got.get("png"), "", problems + got["problems"]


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


# ---- the checks -----------------------------------------------------------------------------

def _cell(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def call(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """One build (module doc): its outputs, what each shows, any problem, and with
    ``keep`` the kept files; or ``{"refused": why}``."""
    from operator_api import ask_refs, company_logo, doc_layout, doc_tables
    from operator_api import report_layout as rl
    from operator_api.insights import Refused, read_sql
    seen = args.get(ask_refs.SESSION_RESULTS)
    if not isinstance(seen, list):
        return {"refused": "A file is built from this answer's own reads: none are here."}
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        return {"refused": "code is the program that makes the file."}
    lists, why = _lists(args, ("data", "files", "keep", "pages", "parts"))
    if why:
        return {"refused": why}
    guard_of = getattr(backend, "_instruct_guard", None)
    guard = guard_of() if callable(guard_of) else None
    if guard is None:
        return {"refused": "Files can't be made right now (the people list is not loaded); "
                "nothing was made."}

    def read_all(statement: str) -> Mapping[str, Any]:
        try:
            return doc_tables.read_all(lambda q: read_sql(backend, reader, q), statement)
        except doc_tables.TableRefused as why:
            raise rl.LayoutRefused([f"its rows can't be read whole: {why}"]) from None
        except Refused as why:
            raise rl.LayoutRefused([f"its rows can't be read: {why.message}"]) from None
    try:
        every = rl.sources_from_events(seen, read_all)
    except rl.LayoutRefused as why:
        return {"refused": "The data can't be read: " + "; ".join(why.problems)}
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
        for n, s in enumerate(sources):
            (work / "data" / f"{n}.json").write_text(json.dumps({
                "result": s.rid, "about": s.about, "columns": list(s.columns),
                "rows": [[_cell(c) for c in r] for r in s.all_rows()], "as_of": s.as_of},
                default=str, ensure_ascii=False), "utf-8")
        logo = company_logo.load(getattr(backend, "state_dir", None))
        if logo:
            ext = {"image/svg+xml": "svg", "image/png": "png", "image/jpeg": "jpg"}[logo["mime"]]
            (work / "in" / f"company-logo.{ext}").write_bytes(
                base64.b64decode(logo["data_uri"].split(",", 1)[1]))
            if ext == "svg":
                _logo_png(work)   # for a library that places pictures, not drawings
        given: dict[str, str] = {}   # a file's name in /work/in -> its handle
        for handle in lists["files"]:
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
        if lists["keep"]:
            out.update(_keep(backend, reader, work, lists["keep"], made, problems_of, guard,
                             given))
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
            png, why, bad = rendered_page(work, name)
            info = {"artifact": True, **({"page_problems": bad} if bad else {})}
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


def _keep(backend: Any, reader: Any, work: Path, keep: Sequence[str], made: Sequence[str],
          problems_of: Mapping[str, list[str]], guard: Any,
          given: Mapping[str, str] = {}) -> dict[str, Any]:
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
        people = sorted({a.lower() for a in _ADDRESS.findall(data.decode("utf-8", "ignore"))})
        row = backend._uploads().prepare(reader.key, name=shown, kind=kind, data=data,
                                         target=None, people=people)
        item = {"file_id": row["file_id"], "name": shown, "kind": kind, "size": row["size"],
                "download_url": f"/api/instruct/files/{row['file_id']}"}
        if kind in PAGES:
            item["artifact_url"] = f"/api/instruct/files/{row['file_id']}/artifact.html"
        if name in given:
            item["version_of"] = given[name]
        if uncalc:
            item["formulas"] = (f"Kept with its formulas' values not stored ({uncalc[:200]}): "
                                "Excel calculates them on opening; a preview may show blanks. "
                                "Say so.")
        kept.append(item)
    return {"kept": kept, "note": "Kept for them only: the app shows each file (and an HTML "
            "page itself) under your answer: say what it holds, never its link."}


GIVE_NAME = "plx.give_files"   # ``operating.local_channel.GIVE_TOOL`` (asserted equal)
GIVE_SPEC: dict[str, Any] = {
    "name": GIVE_NAME,
    "description": (
        "The files a command of the Ask's workspace gave the person (plx-give), each read "
        "out of the sandbox into a private file of the session's host: kept for the person "
        "as plx.build_file keeps a file. Reached from the workspace only."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["files"],
        "properties": {"files": {"type": "array", "items": {
            "type": "object", "required": ["name", "path"],
            "properties": {"name": {"type": "string"}, "path": {"type": "string"},
                           "size": {"type": "integer"}}}}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}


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


def give(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """``plx.give_files`` (``GIVE_SPEC``): the files a workspace command gave the person,
    kept for ``reader`` only exactly as a built file is (``_keep``: an interactive page
    run and used first and refused on its problems, a workbook's formulas kept with their
    values, the people it names recorded with it): ``{"kept": [...]}`` with each file's
    download link, or ``not_kept`` saying why nothing was kept."""
    files = args.get("files") if isinstance(args, Mapping) else None
    unknown = set(args or {}) - set(GIVE_SPEC["inputSchema"]["properties"])
    if unknown or not isinstance(files, list) or not files or not all(
            isinstance(f, Mapping) and isinstance(f.get("name"), str)
            and isinstance(f.get("path"), str) for f in files):
        return {"kept": [], "not_kept": "files: the given files' names and paths"}
    bad = [f"{f['name']}: {why}" for f in files for why in [_private_file(f["path"])] if why]
    if bad:
        return {"kept": [], "not_kept": "nothing was kept: " + "; ".join(bad)}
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
        for name in names:
            problems_of[name] = []
            if _ext(name) in PAGES:   # a page is run and used before it is kept
                info, _why = _look(work, name, [], [], None, [])
                problems_of[name] = [f"{name}: {p}" for p in info.get("page_problems", [])]
        got = _keep(backend, reader, work, names, names, problems_of, guard)
    return {"kept": got.get("kept") or [],
            **({"not_kept": got["not_kept"]} if got.get("not_kept") else {})}


__all__ = ["ARTIFACT_CSP", "GIVE_NAME", "GIVE_SPEC", "LOOK_NAME", "LOOK_SPEC", "NAME", "SPEC",
           "call", "give", "look", "run"]
