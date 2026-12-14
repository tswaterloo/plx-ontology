"""A file seen as its pages, as Word, PowerPoint, Excel or a PDF reader prints it, and a
workbook seen as its grid: the app's file viewer (``/api/files/pages``, ``/api/files/grid``).

* **the door** (``opened``): a file the Ask made or kept for the person (``file:<id>``,
  ``backend.instruct_file``: theirs only) or a mail attachment or SharePoint file their
  access opens now (``source_viewer._kept``, the door ``/api/files/original`` uses). Not one
  they may open reads as not found; each request goes through the door again.
* **pages**: a PDF as it is; an office file printed to PDF by LibreOffice in the sandbox the
  Ask's files are rendered in (``file_build._pdf_of``: a spreadsheet each sheet whole on one
  page, as on screen); each page drawn by poppler's ``pdftoppm`` at the resolution asked
  (the app's zoom). Every page is reachable: the count is the PDF's own.
* **the cache**: the printed PDF and each drawn page kept by the file's digest (the same
  bytes print the same pages) in a private folder (``PLX_RENDER_CACHE``, else under the
  temporary folder), read only after the door opened the file for this reader. The folder
  is held under ``CACHE_BYTES`` by removing the least recently used files: a disk bound on
  a copy, never on what is shown.

What could not be printed or drawn is said (``FilePagesRefused``, a 503 the app shows with
the download), never a blank page.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

from .errors import UserFacing

LOG = logging.getLogger("operator_api.file_pages")
OFFICE = frozenset("docx doc pptx ppt xlsx xlsm xls odt ods odp rtf".split())
SHEETS = frozenset("xlsx xlsm xls ods csv".split())
DPI_LOW, DPI_HIGH = 48, 288          # the zoom's range (the app asks within it)
CACHE_BYTES = 2 << 30
MOST_PIXELS = 40_000_000             # one drawn page's width x height: a bigger page is drawn at a lower dpi
DRAW_SECONDS = 90.0                  # one page's drawing process (a hung tool, not a cut)
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_FILE_ID = re.compile(r"f_[0-9a-f]{24}")


class FilePagesRefused(UserFacing):
    """The file is not shown as pages (or a grid) here: ``code``, the sentence the person
    reads, and the status the route answers with (503: try again or download; 422: this
    view does not show that kind)."""

    def __init__(self, code: str, message: str, status: int = 503) -> None:
        super().__init__(code, message, status)


def ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def opened(backend: Any, reader: Any, handle: str) -> tuple[str, bytes]:
    """(file name, bytes) of ``handle`` through the reader's own door; LookupError when it
    is not theirs to open."""
    handle = (handle or "").strip()
    if handle.startswith("file:"):
        fid = handle[len("file:"):]
        if not _FILE_ID.fullmatch(fid):
            raise LookupError("not_found")
        try:
            data, kind, name = backend.instruct_file(reader, fid)
        except UserFacing as why:
            if why.status == 404:
                raise LookupError("not_found") from None
            raise
        return name or f"{fid}.{kind}", data
    from . import source_viewer
    got = source_viewer._kept(backend, reader, handle)
    return str(got.name or ""), bytes(got.content)


def _cache_dir() -> Path:
    root = Path(os.environ.get("PLX_RENDER_CACHE") or Path(tempfile.gettempdir())
                / "plx-render-cache")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _put(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)   # never a half-written copy left in the cache
        raise
    _trim(path.parent)


def _trim(root: Path) -> None:
    """The cache held under ``CACHE_BYTES``: the least recently used files go first."""
    try:
        files = [(p.stat(), p) for p in root.iterdir() if p.is_file()]
    except OSError as err:
        LOG.warning("render cache not trimmed: %s", type(err).__name__)
        return
    total = sum(st.st_size for st, _p in files)
    for st, p in sorted(files, key=lambda x: max(x[0].st_atime, x[0].st_mtime)):
        if total <= CACHE_BYTES:
            break
        try:
            p.unlink()
            total -= st.st_size
        except OSError:
            pass


def _office_pdf(name: str, data: bytes) -> bytes:
    """An office file printed to PDF by LibreOffice in the Ask's sandbox
    (``file_build._pdf_of``)."""
    from . import file_build
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plx-pages-", dir=root) as tmp:
        work = Path(tmp)
        for sub in ("out", "render", "in"):
            (work / sub).mkdir()
        safe = file_build._safe(name)
        (work / "out" / safe).write_bytes(data)
        try:
            printed, why = file_build._pdf_of(work, safe)
        except FileNotFoundError:
            raise FilePagesRefused("no_sandbox", "Its pages can't be printed on this server "
                                   "(the sandbox is not installed): download it to open "
                                   "it.") from None
        # the printed file lives in the work folder: read before the folder goes
        pdf = printed.read_bytes() if printed is not None else None
    if pdf is None:
        LOG.warning("file pages: %s not printed: %s", ext(name), why[:300])
        raise FilePagesRefused("not_printed", f"Its pages couldn't be printed here ({why[:200]})"
                               ": download it to open it.")
    return pdf


def pdf_of(name: str, data: bytes) -> tuple[str, bytes]:
    """(the file's digest, its pages as a PDF): the PDF itself, or the office file printed
    (kept by digest)."""
    kind = ext(name)
    digest = hashlib.sha256(data).hexdigest()
    if kind == "pdf":
        return digest, data
    if kind not in OFFICE and kind != "csv":
        raise FilePagesRefused("not_pages", "This kind of file has no pages to show.", 422)
    cached = _cache_dir() / f"{digest}.pdf"
    with _lock(digest):
        try:
            return digest, cached.read_bytes()
        except FileNotFoundError:
            pass
        pdf = _office_pdf(name, data)
        _put(cached, pdf)
    return digest, pdf


_SIZE = re.compile(r"^Page\s+\d+\s+size:\s+([\d.]+)\s+x\s+([\d.]+)\s+pts", re.M)
_PAGES = re.compile(r"^Pages:\s+([0-9]+)", re.M)


def _sandbox_started(done: Any, what: str) -> None:
    """FilePagesRefused when the sandbox itself did not start (bwrap's own error): said as
    the server's, never as a damaged file."""
    if done.returncode != 0 and str(done.stderr or "").startswith("bwrap:"):
        LOG.warning("file pages: the sandbox did not start: %s", str(done.stderr)[:300])
        raise FilePagesRefused("no_sandbox", f"Its pages can't be {what} on this server (the "
                               "sandbox could not start): download it to open it.")


def _info(pdf: bytes, page: int = 1) -> tuple[int, float, float]:
    """(page count, width pt, height pt of ``page``) read by poppler's pdfinfo in the
    build sandbox (``file_build.run``: bounded memory, address space, CPU and time), never
    parsed in the API process. LookupError for a page the file lacks; FilePagesRefused when
    it can't be read."""
    from . import file_build
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plx-pages-", dir=root) as tmp:
        work = Path(tmp)
        (work / "f.pdf").write_bytes(pdf)
        try:
            done = file_build.run(work, ["pdfinfo", "-f", str(page), "-l", str(page),
                                         "/work/f.pdf"], timeout=DRAW_SECONDS)
        except FileNotFoundError:
            raise FilePagesRefused("no_sandbox", "Its pages can't be read on this server "
                                   "(the sandbox is not installed): download it to open "
                                   "it.") from None
    _sandbox_started(done, "read")
    said = done.stderr.lower()
    if "wrong page range" in said or "can not be after" in said:
        raise LookupError("not_found")
    m, box = _PAGES.search(done.stdout), _SIZE.search(done.stdout)
    if done.returncode != 0 or m is None or box is None:
        LOG.warning("file pages: pdfinfo exit %s %s", done.returncode, done.stopped[:120])
        raise FilePagesRefused("unreadable", "Its pages couldn't be read here (an encrypted "
                               "or damaged PDF): download it to open it.")
    pages = int(m.group(1))
    return pages, float(box.group(1)), float(box.group(2))


def count(pdf: bytes) -> int:
    """A PDF's page count (pdfinfo in the sandbox)."""
    return _info(pdf)[0]


def pages(name: str, data: bytes) -> dict[str, Any]:
    """What the viewer needs before it draws: the page count and the first page's size
    (points), so every page gets its place before it is drawn."""
    digest, pdf = pdf_of(name, data)
    n, w, h = _info(pdf)
    return {"pages": n, "digest": digest, "width_pt": w, "height_pt": h}


def fit_dpi(width_pt: float, height_pt: float, dpi: int) -> int:
    """``dpi``, lowered until the page is at most ``MOST_PIXELS``; FilePagesRefused when it
    would still be above at the lowest zoom (``DPI_LOW``)."""
    area = max(width_pt * height_pt, 1.0)
    fit = int((MOST_PIXELS / area) ** 0.5 * 72)
    if fit < DPI_LOW:
        raise FilePagesRefused("page_too_large", f"This page is {width_pt:,.0f} x "
                               f"{height_pt:,.0f} pt, too large to draw here even at the "
                               "lowest zoom: download the file to open it.", 422)
    return min(dpi, fit)


def page_png(name: str, data: bytes, page: int, dpi: int) -> tuple[bytes, int]:
    """(page ``page`` (1-based) drawn, the dpi it was drawn at): ``dpi`` kept by digest, page
    and dpi, or lowered when the page would exceed ``MOST_PIXELS`` (the caller says so);
    LookupError when the file has no such page. Drawn by pdftoppm in the build sandbox."""
    dpi = max(DPI_LOW, min(DPI_HIGH, int(dpi)))
    digest, pdf = pdf_of(name, data)
    cached = _cache_dir() / f"{digest}-p{page}-{dpi}.png"
    made = cached.with_suffix(".dpi")
    try:
        return cached.read_bytes(), int(made.read_text())
    except (FileNotFoundError, ValueError):
        pass
    _n, w, h = _info(pdf, page)
    drawn = fit_dpi(w, h, dpi)
    from . import file_build
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plx-pages-", dir=root) as tmp:
        work = Path(tmp)
        (work / "f.pdf").write_bytes(pdf)
        try:
            done = file_build.run(work, ["pdftoppm", "-png", "-r", str(drawn), "-f", str(page),
                                         "-l", str(page), "-singlefile", "/work/f.pdf",
                                         "/work/page"], timeout=DRAW_SECONDS)
        except FileNotFoundError:
            raise FilePagesRefused("no_sandbox", "Its pages can't be drawn on this server "
                                   "(the sandbox is not installed): download it to open "
                                   "it.") from None
        _sandbox_started(done, "drawn")
        png = work / "page.png"
        if done.returncode != 0 or not png.is_file():
            LOG.warning("file pages: pdftoppm exit %s %s", done.returncode, done.stopped[:120])
            raise FilePagesRefused("not_drawn", "This page couldn't be drawn just now: try "
                                   "again, or download the file.")
        got = png.read_bytes()
    _put(cached, got)
    _put(made, str(drawn).encode())
    return got, drawn


GRID_ROWS = 2000      # rows holding cells per answer (a page of the sheet): the rest by
GRID_CELLS = 200_000  # ``grid_rows``, window by window, so every row is reachable


def _grid_files(name: str, data: bytes) -> tuple[Path, str]:
    """(the cache folder, the digest) of the workbook's laid-out grid: read by
    ``operating.xlsx_grid`` in the build sandbox (bounded memory, CPU and time: a packed
    bomb or a huge sheet stops there, never in the API), kept by digest as ``meta.json``
    and one row-per-line file per sheet."""
    from operating import xlsx_grid
    from . import file_build
    if ext(name) not in ("xlsx", "xlsm", "csv"):
        raise FilePagesRefused("not_a_workbook", "This view shows Excel workbooks (.xlsx) "
                               "and CSV files; this one is shown as its pages.", 422)
    digest = hashlib.sha256(data).hexdigest()
    cache = _cache_dir()
    meta = cache / f"{digest}.grid.meta.json"
    with _lock(digest + ".grid"):
        if meta.is_file():
            return cache, digest
        root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="plx-grid-", dir=root) as tmp:
            work = Path(tmp)
            (work / "out").mkdir()
            # formulas without stored values are calculated first (LibreOffice in the
            # sandbox), so the grid shows their values, never blanks
            safe = file_build._safe(name)
            (work / "out" / safe).write_bytes(data)
            calc, uncalc = file_build.recalculated(work, safe)
            (work / "out" / safe).unlink()
            (work / "in.bin").write_bytes(calc if calc is not None else data)
            shutil.copyfile(xlsx_grid.__file__, work / "xlsx_grid.py")
            exe, env_dir = file_build._python()
            try:
                done = file_build.run(work, [exe, "-I", "/work/xlsx_grid.py", "/work/in.bin",
                                             name, "/work/out"], extra=[env_dir],
                                      timeout=DRAW_SECONDS)
            except FileNotFoundError:
                raise FilePagesRefused("no_sandbox", "This workbook can't be laid out on this "
                                       "server (the sandbox is not installed): download it "
                                       "to open it.") from None
            _sandbox_started(done, "laid out")
            refused = work / "out" / "refused.json"
            if refused.is_file():
                said = json.loads(refused.read_text("utf-8"))
                raise FilePagesRefused(str(said.get("code") or "unreadable"),
                                       str(said.get("message") or ""), 422)
            if done.returncode != 0 or not (work / "out" / "meta.json").is_file():
                LOG.warning("file pages: grid exit %s %s", done.returncode,
                            (done.stopped or done.stderr)[-300:])
                raise FilePagesRefused("not_laid_out", "This workbook couldn't be laid out "
                                       "here (" + (done.stopped or "it ran out of the memory "
                                       "or time it is given") + "): the Print view or the "
                                       "download shows it.", 422)
            if uncalc:   # said under every sheet, never a silent blank
                meta_path = work / "out" / "meta.json"
                got = json.loads(meta_path.read_text("utf-8"))
                for sheet in got["sheets"]:
                    sheet["notes"].append(f"Its formulas could not be calculated here "
                                          f"({uncalc[:160]}): a formula cell with no stored "
                                          "value shows blank; Excel calculates it on opening.")
                meta_path.write_text(json.dumps(got), "utf-8")
            for part in sorted((work / "out").glob("sheet*.jsonl")):
                shutil.move(str(part), cache / f"{digest}.grid.{part.stem}.jsonl")
            shutil.move(str(work / "out" / "meta.json"), meta)
    return cache, digest


def _rows(path: Path, start: int, end: Optional[int]) -> tuple[list[list[Any]], Optional[int]]:
    """The cells of the rows from ``start`` (to ``end``, exclusive; None: no end) of one
    sheet's file, read line by line, at most ``GRID_ROWS`` rows holding cells and about
    ``GRID_CELLS`` cells (a row is never split) per call: a page of the sheet, not a cut;
    and the first row after them that holds cells (None: none), where the next call starts."""
    cells: list[list[Any]] = []
    rows = 0
    try:
        fh = path.open(encoding="utf-8")
    except FileNotFoundError:
        return cells, None
    with fh:
        for line in fh:
            r, row = json.loads(line)
            if r < start:
                continue
            if (end is not None and r >= end) or rows >= GRID_ROWS or len(cells) >= GRID_CELLS:
                return cells, r
            cells.extend([r, *cell] for cell in row)
            rows += 1
    return cells, None


def grid(name: str, data: bytes) -> dict[str, Any]:
    """A workbook (or CSV) as its grid: every sheet with the cells of its first
    ``GRID_ROWS`` rows holding cells; ``more_from`` names the first row not in it (``grid_rows`` gives
    the rest, every row)."""
    cache, digest = _grid_files(name, data)
    got = json.loads((cache / f"{digest}.grid.meta.json").read_text("utf-8"))
    for i, sheet in enumerate(got["sheets"]):
        sheet["cells"], sheet["more_from"] = _rows(
            cache / f"{digest}.grid.sheet{i}.jsonl", 0, None)
    return got


def grid_rows(name: str, data: bytes, sheet: int, start: int, end: int) -> dict[str, Any]:
    """The cells of rows ``start`` to ``end`` (exclusive) of sheet ``sheet``, at most a
    page of them (``_rows``), and the first row after them holding cells (``more_from``,
    where the next window starts; None: none)."""
    cache, digest = _grid_files(name, data)
    meta = json.loads((cache / f"{digest}.grid.meta.json").read_text("utf-8"))
    if not 0 <= sheet < len(meta["sheets"]):
        raise LookupError("not_found")
    cells, more = _rows(cache / f"{digest}.grid.sheet{sheet}.jsonl", start, end)
    return {"cells": cells, "more_from": more}
