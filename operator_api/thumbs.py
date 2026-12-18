"""A file's thumbnail for the library (``shared_routes``: ``/api/shared/made/{id}/thumb``,
``/api/shared/items/{id}/thumb``): the first screen of an interactive page as headless
Chromium shows it in the build sandbox (its scripts run; nothing loads from outside), and the
first page of a Word, Excel, PowerPoint or PDF file as printed (``file_pages.page_png``, the
viewer's own drawing, in the same sandbox).

The picture is the TOP of the file at a legible scale, as Claude's gallery shows one (owner
12-15: a whole page shrunk into a card read as an empty white box): drawn sharp, then cut to
the card's shape from the top-left corner of what is on the page (its own margins trimmed,
found against the page's own background colour), so the first heading and the table or chart
under it read. With it are kept the file's own colour (``tone``: the most used saturated colour
of that picture; none when it has none, and the card stays neutral) and its own title
(``title``: an HTML page's ``<title>`` or first heading, a document's first line of text),
which the library shows instead of the file name. Pillow cuts and measures the picture; a
server without it keeps the uncut picture and no tone, and says so in the log.

Kept by the file's digest (a new version of a file is new bytes, so a new thumbnail) in the
render cache (``file_pages``). Drawing takes seconds, so it never runs in a request: the
first ask starts it in the background and answers ``pending``; the app shows a quiet
placeholder and asks again. What could not be drawn is kept as a failure (with why) for
``FAILED_SECONDS``, said to the app, and tried again after.
"""
from __future__ import annotations

import hashlib
import logging
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from html.parser import HTMLParser
from typing import Any, Optional

LOG = logging.getLogger("operator_api.thumbs")

PAGE_KINDS = frozenset({"html", "htm"})
DRAWN_KINDS = frozenset({"pdf", "docx", "doc", "xlsx", "xls", "pptx", "ppt", "odt", "ods",
                         "odp", "rtf", "csv", "txt", "md"})
FAILED_SECONDS = 600
SCREEN = (1100, 1500)         # the top of a page, drawn at full size (then cut)
ASPECT = 1.73                 # width / height of the card's sheet the picture fills
OUT_WIDTH = 880               # the kept picture's width (about twice the card's, for sharp screens)
DRAW_DPI = 150                # a printed page's drawing (its text then reads once cut)
DRAW_SECONDS = 90
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="thumbs")
_RUNNING: dict[str, int] = {}   # digest -> bytes held while it waits or is drawn
_GUARD = threading.Lock()
# The file bytes the queue may hold at once (a memory guard, not a limit on what is drawn):
# a file that does not fit now is said to be pending and asked for again; it is queued as
# soon as the queue has room (one file larger than this is queued alone).
QUEUE_BYTES = 256 * 1024 * 1024


_HOME: list[Optional[Path]] = [None]


def register(state_dir: Any) -> None:
    """Keep thumbnails under ``<state_dir>/thumbs`` (``app.create_app``): kept across
    restarts (the render cache is the service's private /tmp, emptied by each restart, so
    every card was drawn again after a deploy) and shared with the ``backfill`` command."""
    if state_dir:
        home = Path(str(state_dir)) / "thumbs"
        # no set-id bit in the mode: the API's unit has RestrictSUIDSGID=true, whose filter
        # refuses any mkdir/chmod asking for one (EPERM), and that crash at start failed both
        # warm switches of 12-15. The state dir is setgid (group plx-state), so the folder
        # takes its group and setgid bit from it without asking.
        try:
            home.mkdir(parents=True, exist_ok=True, mode=0o770)
        except OSError as err:
            # the API serves without it: thumbnails go to the render cache (emptied by each
            # restart, so they are drawn again), said here, never a crash at start
            LOG.warning("thumbnails: %s could not be made (%s: %s); FALLBACK: kept in the "
                        "render cache until it can", home, type(err).__name__, err.strerror)
            _HOME[0] = None
        else:
            _HOME[0] = home
    # every file kept in the one store (an Ask file, an Assist document, a shared page or
    # file, a new version) starts its thumbnail at once, in the background
    from operating import made_store
    if start_kept not in made_store.ON_FILE_KEPT:
        made_store.ON_FILE_KEPT.append(start_kept)


def start_kept(name: str, kind: str, data: bytes) -> None:
    """A kept file's thumbnail started now (``thumb`` queues it; a kind with none is said)."""
    state, _png, why = thumb(name, kind or (name.rsplit(".", 1)[-1] if "." in name else ""),
                             data)
    if state == "none" and why:
        LOG.info("kept file has no thumbnail now (%s): %s", kind, why)


def _root() -> Path:
    import os
    named = os.environ.get("PLX_THUMB_DIR")
    if named:
        Path(named).mkdir(parents=True, exist_ok=True)
        return Path(named)
    if _HOME[0] is not None:
        return _HOME[0]
    from .file_pages import _cache_dir
    return _cache_dir()


def _paths(digest: str) -> tuple[Path, Path]:
    root = _root()
    # thumb3: cut to the card, sheets as their used range, titles as the file shows them
    # (the pictures and titles of before are never served: each is drawn once more)
    return root / f"thumb3-{digest}.png", root / f"thumb3-{digest}.failed"


def _meta_path(digest: str) -> Path:
    return _root() / f"thumb3-{digest}.json"


def _page_png(data: bytes) -> bytes:
    """The top of an interactive page as it shows (its scripts run), in the sandbox."""
    from . import file_build
    chrome = file_build._chromium()
    if chrome is None:
        raise RuntimeError("no headless browser on this server")
    root = Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="plx-thumb-", dir=root) as tmp:
        work = Path(tmp)
        (work / "render").mkdir()
        (work / ".home").mkdir()
        (work / "render" / "page.html").write_bytes(data)
        try:
            file_build.run(work, [chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
                                  "--hide-scrollbars", "--user-data-dir=/work/.home/chrome",
                                  f"--window-size={SCREEN[0]},{SCREEN[1]}",
                                  "--virtual-time-budget=4000",
                                  "--screenshot=/work/render/shot.png",
                                  "file:///work/render/page.html"],
                           extra=[file_build._browser_dir(chrome)], timeout=DRAW_SECONDS,
                           address_space=False)
        except (subprocess.SubprocessError, OSError) as err:
            raise RuntimeError(f"the browser did not run ({type(err).__name__})") from err
        shot = work / "render" / "shot.png"
        if not shot.is_file():
            raise RuntimeError("the page could not be drawn")
        return shot.read_bytes()


SHEET_KINDS = frozenset({"xlsx", "xlsm", "csv"})
GRID_ROWS, GRID_COLS = 8, 5      # the cells a sheet's card shows: the top-left of what it holds, readable
_CH_PX = 11                      # a character's width at the card's type size (for autofit)


def _col(n: int) -> str:
    out = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def sheet_html(name: str, data: bytes) -> str:
    """A workbook's fullest visible sheet, as Excel shows it at a glance: its used
    range (from its first filled row and column, never the blank space around it), at most
    ``GRID_ROWS`` x ``GRID_COLS`` of it, each column as wide as its widest text (autofit,
    never narrower than the sheet's own width), text running on into empty cells to its right
    as Excel does, the cells' own bold, colour and fill, the first row of the range set apart
    as its header, column letters and row numbers in grey (``file_pages.grid``: the app's
    grid reader, in the build sandbox)."""
    import html as h
    from . import file_pages
    grid = file_pages.grid(name, data)
    styles = grid.get("styles") or [{}]
    # the visible sheet that holds the most (a workbook opening on a one-line "Summary" tab
    # showed a single title line, 12-15 live): its bulk, never an empty tab
    held = [(sum(1 for c in s.get("cells") or () if str(c[2]).strip()), i, s)
            for i, s in enumerate(grid.get("sheets") or ()) if not s.get("hidden")]
    held = [h for h in held if h[0]]
    if not held:
        raise RuntimeError("the workbook has no cells to show")
    sheet = max(held, key=lambda h: (h[0], -h[1]))[2]
    filled = [c for c in sheet["cells"] if str(c[2]).strip()]
    r0 = min(c[0] for c in filled)
    c0 = min(c[1] for c in filled)
    cells: dict[tuple[int, int], tuple[str, str, dict[str, Any]]] = {}
    for cell in filled:
        r, c, text, style, kind = cell[:5]
        if r0 <= r < r0 + GRID_ROWS and c0 <= c < c0 + GRID_COLS:
            st = styles[style] if isinstance(style, int) and 0 <= style < len(styles) else {}
            cells[(r - r0, c - c0)] = (str(text), str(kind), st if isinstance(st, dict) else {})
    rows = max(r for r, _c in cells) + 1
    cols = max(c for _r, c in cells) + 1
    own_px = {}
    for spec in sheet.get("cols") or ():
        for c in range(int(spec.get("from", 0)), int(spec.get("to", 0)) + 1):
            if spec.get("px"):
                own_px[c] = int(spec["px"])
    default_px = int(sheet.get("default_col_px") or 64)
    widths = []
    for c in range(cols):
        longest = max((len(cells[(r, c)][0]) for r in range(rows) if (r, c) in cells
                       and not _spills(cells, r, c, cols)), default=0)
        widths.append(min(max(own_px.get(c + c0, default_px), longest * _CH_PX + 24), 360))
    head = "".join(f'<th style="width:{w}px">{_col(c + c0)}</th>' for c, w in enumerate(widths))
    body = []
    for r in range(rows):
        tds, c = [], 0
        while c < cols:
            text, kind, st = cells.get((r, c), ("", "s", {}))
            span = 1
            if text and kind != "n":            # text runs on into empty cells to its right
                while c + span < cols and (r, c + span) not in cells:
                    span += 1
            look = []
            if st.get("b") or r == 0:
                look.append("font-weight:600")
            if st.get("i"):
                look.append("font-style:italic")
            if isinstance(st.get("c"), str) and st["c"].startswith("#"):
                look.append(f"color:{h.escape(st['c'])}")
            if isinstance(st.get("bg"), str) and st["bg"].startswith("#"):
                look.append(f"background:{h.escape(st['bg'])}")
            elif r == 0:
                look.append("background:#eef1ec")
            align = st.get("ha") or ("right" if kind == "n" else "left")
            look.append(f"text-align:{h.escape(str(align))}")
            tds.append(f'<td colspan="{span}" style="{";".join(look)}">{h.escape(text)}</td>')
            c += span
        body.append(f"<tr><th>{r + r0 + 1}</th>{''.join(tds)}</tr>")
    return ("<!doctype html><meta charset=utf-8><style>"
            "body{margin:0;background:#fff;font:23px/1.25 Calibri,Carlito,Arial,sans-serif;"
            "color:#1f1f1f}table{border-collapse:collapse;table-layout:fixed}"
            "th,td{border:1px solid #dfe2dc;height:38px;padding:0 12px;white-space:nowrap;"
            "overflow:hidden;text-overflow:ellipsis}"
            "th{background:#f3f4f1;color:#70746c;font-weight:400;font-size:15px;text-align:center}"
            "tr th:first-child{width:44px}</style>"
            f'<table><tr><th style="width:44px"></th>{head}</tr>{"".join(body)}</table>')


def _spills(cells: dict[tuple[int, int], Any], r: int, c: int, cols: int) -> bool:
    """Whether the text in (r, c) runs on into an empty cell to its right (then it does not
    set its own column's width, as in Excel)."""
    text, kind, _st = cells[(r, c)]
    return bool(text) and kind != "n" and c + 1 < cols and (r, c + 1) not in cells


def _draw(name: str, kind: str, data: bytes) -> bytes:
    if kind in PAGE_KINDS:
        return _page_png(data)
    if kind in SHEET_KINDS:
        try:
            return _page_png(sheet_html(name, data).encode("utf-8"))
        except Exception as err:  # noqa: BLE001 - its printed page instead, said
            LOG.info("sheet thumbnail drawn as its printed page (%s)", type(err).__name__)
    from . import file_pages
    png, _dpi = file_pages.page_png(name, data, 1, DRAW_DPI)
    return png


def framed(png: bytes) -> tuple[bytes, Optional[str]]:
    """(the picture cut to the card from the top-left of what is drawn, its tone): see the
    module doc. Unchanged with no tone when Pillow is missing or the bytes are no picture."""
    try:
        from PIL import Image, ImageChops
    except ImportError:
        LOG.warning("thumbnail kept uncut: Pillow is not installed here")
        return png, None
    import io
    try:
        im = Image.open(io.BytesIO(png)).convert("RGB")
    except Exception as err:  # noqa: BLE001 - not a picture: kept as drawn, said
        LOG.warning("thumbnail kept uncut: not a picture (%s)", type(err).__name__)
        return png, None
    width, height = im.size
    ground = im.getpixel((1, 1))        # the page's own background, at its corner
    marks = ImageChops.difference(im, Image.new("RGB", im.size, ground)).convert("L") \
        .point(lambda v: 255 if v > 24 else 0)
    box = marks.getbbox() or (0, 0, width, height)
    pad = max(8, round(width * 0.03))
    # as wide as what is on it (never under 70% of the page: a small table printed large is
    # not zoomed further into a few giant words)
    w = min(width, max(box[2] - box[0] + 2 * pad, round(width * 0.7)))
    left = max(0, min(box[0] - pad, width - w))
    top = max(0, box[1] - pad)
    h = round(w / ASPECT)
    part = im.crop((left, top, left + w, min(height, top + h)))
    # made smaller to fit, never larger than drawn (a small sheet printed on its own small
    # page stays at its own size: enlarged, its few cells read as giant words)
    if w > OUT_WIDTH:
        part = part.resize((OUT_WIDTH, round(part.height * OUT_WIDTH / w)), Image.LANCZOS)
    cut = Image.new("RGB", (OUT_WIDTH, round(OUT_WIDTH / ASPECT)), ground)
    cut.paste(part, (0, 0))
    out = io.BytesIO()
    cut.save(out, "PNG", optimize=True)
    return out.getvalue(), _tone(cut)


def _tone(im: Any) -> Optional[str]:
    """The picture's most used saturated colour as ``#rrggbb``; None when it has none (a
    page of black text on white)."""
    import colorsys
    small = im.resize((96, round(96 / ASPECT)))
    best: tuple[int, Optional[str]] = (0, None)
    for count, (r, g, b) in small.getcolors(96 * 96) or ():
        _h, light, sat = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
        if sat >= 0.35 and 0.2 <= light <= 0.8 and count > best[0]:
            best = (count, f"#{r:02x}{g:02x}{b:02x}")
    # a colour on a sliver of the picture is an accent, not the file's colour
    return best[1] if best[0] >= 0.01 * small.size[0] * small.size[1] else None


class _Title(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title, self.heading, self._in = "", "", ""

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("title", "h1", "h2") and not self._in:
            self._in = tag

    def handle_endtag(self, tag: str) -> None:
        if tag == self._in:
            self._in = ""

    def handle_data(self, data: str) -> None:
        if self._in == "title" and not self.title:
            self.title = " ".join(data.split())
        elif self._in in ("h1", "h2") and not self.heading:
            self.heading = " ".join(data.split())


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_MOST_XML = 32 << 20         # an Office part read for its title (a memory bound on a packed part)
MOST_ENTRIES = 20_000        # the parts an Office file may hold for its title to be read
TITLE_SECONDS = 20           # a title is read in a child process, ended after this
TITLE_MEMORY = 1 << 30       # and within this address space


def _part(z: Any, name: str) -> Optional[bytes]:
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > _MOST_XML:
        raise ValueError(f"{name} is larger than a title is read from")
    return z.read(name)


def _office_title(kind: str, data: bytes) -> Optional[str]:
    """An Office file's own title, as it shows it: (Word) the first paragraph at outline level
    0 (a Title or Heading 1 style, by the style's own outline level) or (PowerPoint) the first
    slide's title placeholder; else its properties' title. None: it declares none."""
    import io
    import zipfile
    from xml.etree import ElementTree as ET
    from operating.doc_read import MAX_UNZIPPED
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        # the same unpacked-size budget the document reader keeps (a zip bomb is never
        # opened), and a count of parts no real document comes near
        if len(infos) > MOST_ENTRIES:
            raise ValueError(f"it holds more than {MOST_ENTRIES} parts")
        if sum(i.file_size for i in infos) > MAX_UNZIPPED:
            raise ValueError("it unpacks to more than can be read safely")
        if kind in ("docx",):
            styles = _part(z, "word/styles.xml")
            level0: set[str] = set()
            if styles:
                for st in ET.fromstring(styles).iter(f"{_W}style"):
                    lvl = st.find(f"{_W}pPr/{_W}outlineLvl")
                    name = st.find(f"{_W}name")
                    if (lvl is not None and lvl.get(f"{_W}val") == "0") or \
                            (name is not None and name.get(f"{_W}val") == "Title"):
                        level0.add(st.get(f"{_W}styleId") or "")
            body = _part(z, "word/document.xml")
            for para in ET.fromstring(body).iter(f"{_W}p") if body else ():
                ppr = para.find(f"{_W}pPr")
                style = ppr.find(f"{_W}pStyle") if ppr is not None else None
                lvl = ppr.find(f"{_W}outlineLvl") if ppr is not None else None
                if (style is not None and style.get(f"{_W}val") in level0) or \
                        (lvl is not None and lvl.get(f"{_W}val") == "0"):
                    text = "".join(t.text or "" for t in para.iter(f"{_W}t")).strip()
                    if text:
                        return text
        if kind in ("pptx",):
            slide = _part(z, "ppt/slides/slide1.xml")
            for sp in ET.fromstring(slide).iter(f"{_P}sp") if slide else ():
                ph = sp.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
                if ph is not None and ph.get("type") in ("title", "ctrTitle"):
                    text = " ".join("".join(t.text or "" for t in p.iter(f"{_A}t"))
                                    for p in sp.iter(f"{_A}p")).strip()
                    if text:
                        return text
        # no visible heading: its properties' title (an exporter's default may be there)
        core = _part(z, "docProps/core.xml")
        if core:
            t = ET.fromstring(core).find(f"{_DC}title")
            if t is not None and (t.text or "").strip():
                return t.text
    return None


def _pdf_title(data: bytes) -> Optional[str]:
    """A PDF's own title: the text set largest on its first page (its heading, by the type
    size the document itself uses), else its properties' title. None: neither. Opened and
    walked through the one PDF reader (``integrations.document_understanding``: ``open_pdf``,
    ``pdf_page_text``); a PDF it cannot open raises, said by the caller."""
    from integrations import document_understanding as du
    reader, failure = du.open_pdf(data)
    if reader is None:
        raise ValueError(f"pdf not opened: {failure}")
    meta = reader.metadata
    said = str(meta.title) if meta is not None and (meta.title or "").strip() else None
    if not reader.pages:
        return said
    runs: list[tuple[float, str]] = []

    def seen(text: str, _cm: Any, tm: Any, _font: Any, size: float) -> None:
        if text and text.strip():
            runs.append((abs(float(size) * float(tm[3] or 1)) or float(size), text))
    du.pdf_page_text(reader.pages[0], visitor=seen)
    if not runs:
        return said           # no visible text: its properties' title, if any
    top = max(size for size, _t in runs)
    return " ".join(t.strip() for size, t in runs if size >= top - 0.5 and t.strip())


def _title_here(name: str, kind: str, data: bytes) -> Optional[str]:
    """The file's own title (module doc), as the file itself declares it: an HTML page's
    ``<title>`` or first heading; an Office file's properties' title, else its first
    top-level heading (Word) or first slide's title (PowerPoint); a PDF's properties' title,
    else the text set largest on its first page; else a document's first line of text. None
    when it states none or cannot be read (the file name is shown)."""
    try:
        if kind in PAGE_KINDS:
            got = _Title()
            got.feed(data.decode("utf-8", "replace"))
            text = got.title or got.heading
        else:
            text = None
            if kind in ("docx", "pptx", "xlsx", "xlsm"):
                text = _office_title(kind, data)
            elif kind == "pdf":
                text = _pdf_title(data)
            if not text and kind not in ("xlsx", "xls", "xlsm", "ods", "csv"):
                # a table's first cell is a column name, not a title
                from operating import doc_read
                text = next((" ".join(line.split()) for line in
                             (doc_read.read(name, data, ocr=False).text or "").splitlines()
                             if line.strip() and not doc_read.PART_MARK.match(line.strip())),
                            "")
    except Exception as err:  # noqa: BLE001 - no title: the file name is shown, said
        LOG.info("thumbnail title not read (%s): %s", kind, type(err).__name__)
        return None
    text = " ".join(str(text or "").split()).strip(" #*-")
    return text[:120] if text else None


def title_of(name: str, kind: str, data: bytes) -> Optional[str]:
    """``_title_here`` read in a child process (``main title``) with ``TITLE_SECONDS`` of
    wall clock and ``TITLE_MEMORY`` of address space: parsing a file someone made never holds
    a drawing worker, a stalled or swollen file is ended and said, and its card keeps its
    file name (None)."""
    import json
    import os
    import subprocess
    import sys

    def bound() -> None:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (TITLE_MEMORY, TITLE_MEMORY))
        resource.setrlimit(resource.RLIMIT_CPU, (TITLE_SECONDS, TITLE_SECONDS + 1))
    root = str(Path(__file__).resolve().parents[1])
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
           "PYTHONPATH": root}
    try:
        done = subprocess.run([sys.executable, "-m", "operator_api.thumbs", "title",
                               "--kind", kind, "--name", name], input=data,
                              capture_output=True, timeout=TITLE_SECONDS, cwd=root, env=env,
                              preexec_fn=bound, check=False)
    except subprocess.TimeoutExpired:
        LOG.warning("thumbnail title not read (%s): still reading after %s s, ended",
                    kind, TITLE_SECONDS)
        return None
    except OSError as err:
        LOG.warning("thumbnail title not read (%s): %s", kind, type(err).__name__)
        return None
    if done.returncode != 0:
        LOG.warning("thumbnail title not read (%s): exit %s %s", kind, done.returncode,
                    done.stderr.decode("utf-8", "replace")[-200:])
        return None
    try:
        got = json.loads(done.stdout or b"null")
    except ValueError:
        LOG.warning("thumbnail title not read (%s): an unreadable answer", kind)
        return None
    return got if isinstance(got, str) and got else None


def look(data: bytes) -> dict[str, Optional[str]]:
    """``{"tone", "title"}`` kept with a drawn thumbnail of these bytes (empty before)."""
    import json
    try:
        got = json.loads(_meta_path(hashlib.sha256(data).hexdigest()).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: got.get(k) for k in ("tone", "title") if isinstance(got.get(k), str)}


def _put(path: Path, data: bytes) -> None:
    """Written whole (a temporary file renamed in), readable by the service's group as well
    as its writer (0640), and the folder held under the render cache's bound (``_trim``)."""
    import os
    import threading as _t
    from .file_pages import _trim
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{_t.get_ident()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    try:
        os.fchmod(fd, 0o640)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _trim(path.parent)


def _make(digest: str, name: str, kind: str, data: bytes) -> None:
    import json
    done, failed = _paths(digest)
    try:
        png, tone = framed(_draw(name, kind, data))
        _put(_meta_path(digest), json.dumps({"tone": tone, "title": title_of(name, kind, data)})
             .encode("utf-8"))
        _put(done, png)
        failed.unlink(missing_ok=True)
    except Exception as error:  # noqa: BLE001 - kept as a failure, said, tried again later
        LOG.warning("thumbnail not drawn (%s): %s", kind, str(error)[:200])
        try:
            _put(failed, str(error)[:300].encode("utf-8", "replace"))
        except OSError:
            pass
    finally:
        with _GUARD:
            _RUNNING.pop(digest, None)


def thumb(name: str, kind: str, data: bytes) -> tuple[str, Optional[bytes], Optional[str]]:
    """(``ready``, png, None), (``pending``, None, None) while it is drawn, or (``none``,
    None, why) for a kind with no thumbnail or one that could not be drawn just now."""
    kind = kind.lower().lstrip(".")
    if kind not in PAGE_KINDS and kind not in DRAWN_KINDS:
        return "none", None, "This kind of file has no preview."
    digest = hashlib.sha256(data).hexdigest()
    done, failed = _paths(digest)
    with _GUARD:
        # read under the same lock the drawing releases its digest under (``_make``): a
        # thumbnail finished between a look outside it and the queue was drawn a second time
        if done.is_file():
            return "ready", done.read_bytes(), None
        if failed.is_file() and time.time() - failed.stat().st_mtime < FAILED_SECONDS:
            return "none", None, "Its preview could not be drawn just now."
        if digest in _RUNNING:
            return "pending", None, None
        held = sum(_RUNNING.values())
        if _RUNNING and held + len(data) > QUEUE_BYTES:
            LOG.info("thumbnail queued later: %d bytes waiting, %d more asked", held, len(data))
            return "pending", None, None
        _RUNNING[digest] = len(data)
        _POOL.submit(_make, digest, name, kind, data)
    return "pending", None, None


def drawn(data: bytes) -> bool:
    """Whether a thumbnail of these bytes is kept."""
    return _paths(hashlib.sha256(data).hexdigest())[0].is_file()


def backfill(store: Any, *, dry_run: bool = False, workers: int = 2,
             say: Any = print) -> dict[str, int]:
    """Draw and keep the thumbnail of every kept file in the one store of made things
    (``made_store``: Ask files, Assist documents, shared pages and files; each item's current
    version) that has none yet, ``workers`` at a time, each in the build sandbox as the
    library's own drawing. ``dry_run``: count only. Counts: ``files`` seen, ``kept`` already
    drawn, ``drawn`` now, ``failed`` (each said, with why), ``none`` (a kind with no
    thumbnail)."""
    counts = {"files": 0, "kept": 0, "drawn": 0, "failed": 0, "none": 0}
    todo: list[tuple[str, str, str]] = []
    with store.engine.tx() as tx:
        rows = tx.q("SELECT v.item_id, v.n, v.name, v.kind FROM made.versions v JOIN made.items i "
                    "ON i.item_id = v.item_id AND v.n = i.current_version "
                    "WHERE i.deleted_at IS NULL AND v.file_id IS NOT NULL")
    for r in rows:
        counts["files"] += 1
        kind = str(r.get("kind") or "").lower().lstrip(".") or \
            (str(r["name"]).rsplit(".", 1)[-1].lower() if "." in str(r["name"]) else "")
        if kind not in PAGE_KINDS and kind not in DRAWN_KINDS:
            counts["none"] += 1
            continue
        todo.append((r["item_id"], str(r["name"]), kind))

    def one(job: tuple[str, str, str]) -> str:
        item_id, name, kind = job
        data = store.body(item_id)
        if data is None:
            say(f"failed {item_id}: its content could not be read")
            return "failed"
        digest = hashlib.sha256(data).hexdigest()
        if _paths(digest)[0].is_file():
            return "kept"
        if dry_run:
            return "drawn"
        _make(digest, name, kind, data)          # the library's own drawing, in the sandbox
        if _paths(digest)[0].is_file():
            return "drawn"
        why = _paths(digest)[1]
        say(f"failed {item_id} ({kind}): "
            f"{why.read_text('utf-8', 'replace')[:200] if why.is_file() else 'not drawn'}")
        return "failed"

    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="thumbs-fill") as pool:
        for got in pool.map(one, todo):
            counts[got] += 1
    return counts


def main(argv: Optional[list[str]] = None) -> int:
    """``python3 -m operator_api.thumbs backfill --state-dir DIR [--dry-run] [--workers N]``:
    the library's thumbnails of every kept file drawn ahead (at low CPU priority); counts
    printed, every failure said."""
    import argparse
    import os
    ap = argparse.ArgumentParser(prog="python3 -m operator_api.thumbs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    fill = sub.add_parser("backfill")
    fill.add_argument("--state-dir", required=True)
    fill.add_argument("--dry-run", action="store_true")
    fill.add_argument("--workers", type=int, default=2)
    one = sub.add_parser("title")        # the child title_of runs: the file on stdin
    one.add_argument("--kind", required=True)
    one.add_argument("--name", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "title":
        import json
        import sys
        print(json.dumps(_title_here(args.name, args.kind, sys.stdin.buffer.read())))
        return 0
    # only the API's own user draws into its thumbnails (it owns <state>/thumbs, made when
    # it starts): files drawn by anyone else could be unreadable to the service
    home = Path(args.state_dir) / "thumbs"
    if not home.is_dir():
        print(f"refused: {home} does not exist yet; the API makes it when it starts")
        return 2
    if home.stat().st_uid != os.geteuid():
        import pwd
        try:
            owner = pwd.getpwuid(home.stat().st_uid).pw_name
        except KeyError:
            owner = str(home.stat().st_uid)
        print(f"refused: run it as the API's own user, the owner of {home} "
              f"(sudo -u {owner} ...)")
        return 2
    os.nice(10)
    register(args.state_dir)
    from operating.made_store import MadeStore
    store = MadeStore.default()
    counts = backfill(store, dry_run=args.dry_run, workers=args.workers)
    print(("would draw " if args.dry_run else "") + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return 1 if counts["failed"] else 0


__all__ = ["thumb", "look", "framed", "title_of", "register", "backfill", "drawn",
           "PAGE_KINDS", "DRAWN_KINDS"]


if __name__ == "__main__":
    raise SystemExit(main())
