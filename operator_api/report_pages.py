"""Designed pages a person reads (``report_page``) as kept files: making the file
of the asked kind from a filled page and keeping the page beside it, the page's own export
links, and reading a kept page back through the file's own door (``instruct_file``).
Evidence: isolated-fixture (``operating/tests/test_report_layout.py``)."""
from __future__ import annotations

import datetime as dt
import io
import json
import logging
import re
from typing import Any, Mapping

from . import models as m
from .errors import UserFacing


def prepare(backend: Any, reader: Any, doc: Mapping[str, str], guard: Any,
            page: Mapping[str, Any]) -> m.InstructDocument:
    """A page the model designed, filled and checked (``report_page.kept``; its words
    already cleaned and masked): the file of the asked kind drawn from it
    (``report_files.make_page``) and the page kept beside it for the report view. A PDF that
    cannot be printed (no engine, or a page running past its width) is made as the Word
    file, logged, and the tool's result says so."""
    from operating import instruct_files as files
    from operator_api import report_files
    from operating.report_pdf import PdfRefused
    from .feedback import clean
    from .instruct_api import _ADDRESS
    kind = doc["kind"] if doc["kind"] in report_files.KINDS else "docx"
    try:
        data = report_files.make_page(kind, page)
    except PdfRefused as why:
        logging.getLogger("operator_api.instruct").warning(
            "report %s not made (%s): made as Word", kind, why.code)
        kind, data = "docx", report_files.make_page("docx", page)
    name = files.file_name(clean(doc.get("name"), guard, 300), kind)
    people = sorted({a.lower() for a in _ADDRESS.findall(json.dumps(page, default=str))})
    row = backend._uploads().prepare(reader.key, name=name, kind=kind, data=data,
                                     target=None, people=people)
    backend._uploads().keep_report(row["file_id"], {"page": dict(page)})
    return m.InstructDocument(name=name, kind=kind, size=row["size"], digest=row["digest"],
                              upload_id=row["upload_id"],
                              download_url=f"/api/instruct/files/{row['file_id']}", folder=None)


def urls(file_id: str, page: Mapping[str, Any]) -> dict[str, str]:
    """The page's own links: the page, its PDF, Word file and workbook, its deck if any."""
    base = f"/api/instruct/files/{file_id}/report"
    return {"page_url": base + ".html", "pdf_url": base + ".pdf", "workbook_url": base + ".xlsx",
            "word_url": base + ".docx", **({"deck_url": base + ".pptx"} if page.get("deck") else {})}


def shown(file_id: str, report: dict[str, Any]) -> dict[str, Any]:
    """The report view's fields of a kept report: a designed page's title, time and links;
    an older kept report model as it was kept."""
    page = report.pop("page", None)
    if not isinstance(page, dict):
        return report
    return {"title": str(page.get("title") or ""), "as_of": page.get("as_of"),
            **urls(file_id, page)}


# A file with no kept report (built in the Ask's sandbox, ``plx.build_file``, or made before
# reports were kept) is shown from its own bytes (``from_file``) in the same payload the app
# renders: its sheets as tables, its text as notes; a kind whose content cannot be shown here
# (a picture, a PDF without a text reader) says so in the payload, never a 404. The bounds
# are the file parsers' own safety bounds (archive sizes, ``instruct_files`` preview caps)
# and a sheet's page of rows (``_SHOWN``, said in its note).
_EVERY = 10 ** 9
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _say(text: str) -> dict[str, Any]:
    return {"text": text, "heading": False}


def _text_notes(text: str) -> list[dict[str, Any]]:
    """Each line of a text a note, a Markdown heading a heading (its marks dropped)."""
    out = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        head = re.match(r"^\s{0,3}#{1,6}\s+(.*)$", line)
        out.append({"text": head.group(1).strip() if head else line, "heading": bool(head)})
    return out


# A file is unzipped and parsed in the build sandbox (``file_build.run``: bounded memory,
# address space, CPU, time and output; no network), never in the API process: a huge or
# zip-bomb attachment can only exhaust the sandbox, which says so. The parser's own byte
# caps still apply inside it. What comes back is bounded: a sheet's page holds at most
# ``_CELLS`` cells (its rows up to that, its note says "Shown here N of M rows"), and an
# answer file over ``_MOST_BYTES`` is never loaded.
_CELLS = 2_000_000
_SHOWN = 20000   # rows of a sheet read per sheet
_MOST_BYTES = 64 * 1024 * 1024
_CHILD = """
import json, sys
sys.path.insert(0, sys.argv[1])
from operator_api import report_pages as rp
name, kind, fn = sys.argv[2], sys.argv[3], sys.argv[4]
data = open("/work/in.bin", "rb").read()
json.dump(getattr(rp, fn)(data, kind, name), open("/work/out.json", "w"), default=str)
"""


def _sandboxed(fn: str, data: bytes, kind: str, name: str) -> Any:
    import os
    import tempfile
    from pathlib import Path
    from . import file_build
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    repo = Path(__file__).resolve().parent.parent
    exe, env_dir = file_build._python()
    with tempfile.TemporaryDirectory(prefix="plx-sheet-", dir=root) as tmp:
        work = Path(tmp)
        (work / "in.bin").write_bytes(data)
        (work / "child.py").write_text(_CHILD, "utf-8")
        try:
            ran = file_build.run(work, [exe, "-I", "/work/child.py", str(repo), name, kind, fn],
                                 extra=[env_dir, str(repo)], timeout=60)
        except FileNotFoundError:
            raise RuntimeError("the sandbox (bubblewrap) is not installed") from None
        if ran.stopped:
            raise RuntimeError(f"its reader was stopped: {ran.stopped}")
        out = work / "out.json"
        if ran.returncode != 0 or not out.is_file():
            raise RuntimeError(f"its reader failed: {ran.stderr[-300:]}")
        if out.stat().st_size > _MOST_BYTES:
            raise RuntimeError("it could not be read in full: its content is too large "
                               "for this view")
        return json.loads(out.read_text("utf-8"))


def _sheet_sections(data: bytes, kind: str, name: str) -> tuple[list[dict[str, Any]],
                                                                 list[dict[str, Any]]]:
    sections, notes = _sandboxed("_sheet_sections_here", data, kind, name)
    return sections, notes


def _sheet_sections_here(data: bytes, kind: str, name: str) -> tuple[list[dict[str, Any]],
                                                                      list[dict[str, Any]]]:
    """Every sheet of a workbook (or a CSV) as a table of text cells, every row; a sheet
    the file declares a document (a Read Me) as notes."""
    from operating.instruct_files import parse_xlsx_preview
    parsed = parse_xlsx_preview(data, name, kind=kind, max_rows=_SHOWN, max_cols=16384,
                                ragged=True)
    sections, notes = [], []
    for sh in parsed.get("sheets") or ():
        if sh.get("kind") == "document":
            notes.append({"text": str(sh.get("name") or ""), "heading": True})
            notes += [_say(" ".join(str(c) for c in row if str(c).strip()))
                      for row in sh.get("rows") or () if any(str(c).strip() for c in row)]
            continue
        rows = [[str(c) if str(c) != "" else None for c in row] for row in sh.get("rows") or ()]
        width = max([len(sh.get("headers") or ())] + [len(r) for r in rows] + [0])
        if len(rows) * max(width, 1) > _CELLS:    # a page of at most _CELLS cells, said below
            rows = rows[:max(1, _CELLS // max(width, 1))]
            sh = {**sh, "truncated": True,
                  "total_rows": int(sh.get("total_rows") or len(rows))}
        heads = list(sh.get("headers") or ()) + [""] * (width - len(sh.get("headers") or ()))
        note = " ".join(x for x in (str(sh.get("subtitle") or ""),) if x)
        if sh.get("truncated"):
            shown_n, total = len(rows), int(sh.get("total_rows") or len(rows))
            note = (note + " " if note else "") + (
                f"Shown here: {shown_n:,} of {total:,} rows and the first {width:,} columns; "
                "the file itself holds every one.")
        sections.append({"name": str(sh.get("name") or ""),
                         "title": str(sh.get("title") or sh.get("name") or ""), "note": note,
                         "columns": [{"name": str(h), "type": "text"} for h in heads],
                         "rows": [r + [None] * (width - len(r)) for r in rows]})
    return sections, notes


def _docx_parts_here(data: bytes, kind: str = "", name: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A Word file's paragraphs as notes (a heading style a heading) and its tables as
    tables, in the body's order of paragraphs, then the tables."""
    import xml.etree.ElementTree as ET
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    body = root.find(f"{_W}body")
    notes, sections = [], []
    for el in list(body) if body is not None else []:
        if el.tag == f"{_W}p":
            text = "".join(t.text or "" for t in el.iter(f"{_W}t")).strip()
            if text:
                style = el.find(f"{_W}pPr/{_W}pStyle")
                val = (style.get(f"{_W}val") or "") if style is not None else ""
                notes.append({"text": text, "heading": val.lower().startswith(("heading",
                                                                                 "title"))})
        elif el.tag == f"{_W}tbl":
            grid = [["".join(t.text or "" for t in tc.iter(f"{_W}t")).strip()
                     for tc in tr.findall(f"{_W}tc")] for tr in el.findall(f"{_W}tr")]
            grid = [r for r in grid if r]
            if not grid:
                continue
            width = max(len(r) for r in grid)
            head, rows = grid[0], grid[1:]
            sections.append({"name": "", "title": "", "note": "",
                             "columns": [{"name": h, "type": "text"}
                                         for h in head + [""] * (width - len(head))],
                             "rows": [[c or None for c in r] + [None] * (width - len(r))
                                      for r in rows]})
    return notes, sections


def _pptx_notes_here(data: bytes, kind: str = "", name: str = "") -> list[dict[str, Any]]:
    """A deck's slides in order: each slide's first line a heading, its other lines notes."""
    import xml.etree.ElementTree as ET
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        slides = sorted((n for n in zf.namelist()
                         if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                        key=lambda n: int(re.findall(r"\d+", n)[-1]))
        notes = []
        for n in slides:
            root = ET.fromstring(zf.read(n))
            lines = ["".join(t.text or "" for t in p.iter(f"{_A}t")).strip()
                     for p in root.iter(f"{_A}p")]
            lines = [x for x in lines if x]
            notes += [{"text": x, "heading": i == 0} for i, x in enumerate(lines)]
    return notes


def _pdf_notes_here(data: bytes, kind: str = "", name: str = "") -> list[dict[str, Any]] | None:
    """A PDF's text page by page, through the one PDF reader's structural walk
    (``document_understanding.open_pdf`` / ``pdf_page_text``: pypdf's plain text, as before);
    None when no reader is installed. A PDF it cannot open raises its failure (said)."""
    from integrations import document_understanding as du
    reader, failure = du.open_pdf(data)
    if reader is None:
        if failure == "pdf_parser_unavailable":
            return None
        raise ValueError(f"pdf_not_opened:{failure}")
    notes = []
    for i, page in enumerate(reader.pages, 1):
        text = du.pdf_page_text(page)
        notes.append({"text": f"Page {i}", "heading": True})
        notes += _text_notes(text)
    return notes


def _html_text(data: bytes) -> str:
    """An HTML page's visible text (scripts and styles left out), one block a line."""
    from html.parser import HTMLParser

    class _Text(HTMLParser):
        BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
                 "section", "article", "header", "footer", "table", "ul", "ol", "td", "th"}

        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.out: list[str] = []
            self.skip = 0

        def handle_starttag(self, tag: str, attrs: Any) -> None:
            if tag in ("script", "style", "template"):
                self.skip += 1
            elif tag in self.BLOCK:
                self.out.append("\n" + ("# " if re.fullmatch(r"h[1-6]", tag) else ""))

        def handle_endtag(self, tag: str) -> None:
            if tag in ("script", "style", "template") and self.skip:
                self.skip -= 1
            elif tag in self.BLOCK:
                self.out.append("\n")

        def handle_data(self, data: str) -> None:
            if not self.skip:
                self.out.append(data)

    p = _Text()
    p.feed(data.decode("utf-8", "replace"))
    return "".join(p.out)


def from_file(data: bytes, kind: str, name: str) -> dict[str, Any]:
    """The report view's fields of a file with no kept report, read from the file itself
    (module note above): ``title`` its name, ``sections`` its tables, ``notes`` its text.
    A file this server cannot read for the view, or one that fails to parse, is the same
    payload with a note saying so (logged): the file itself stays one click away."""
    kind = (kind or "").lower()
    title = re.sub(r"\.[A-Za-z0-9]+$", "", name or "") or (name or "")
    out: dict[str, Any] = {"title": title, "sections": [], "notes": []}
    try:
        if kind in ("xlsx", "xlsm", "csv"):
            out["sections"], out["notes"] = _sheet_sections(data, kind, name)
        elif kind == "tsv":
            text = data.decode("utf-8-sig", "replace").replace("\t", ",")
            out["sections"], out["notes"] = _sheet_sections(text.encode("utf-8"), "csv", name)
        elif kind == "docx":
            out["notes"], out["sections"] = tuple(_sandboxed("_docx_parts_here", data, kind, name))
        elif kind == "pptx":
            out["notes"] = _sandboxed("_pptx_notes_here", data, kind, name)
        elif kind in ("html", "htm"):
            out["notes"] = _text_notes(_html_text(data))
        elif kind in ("md", "txt", "json", "xml", "svg"):
            out["notes"] = _text_notes(data.decode("utf-8", "replace"))
        elif kind == "pdf":
            got = _sandboxed("_pdf_notes_here", data, kind, name)
            if got is None:
                out["notes"] = [_say("This server has no PDF text reader: open the file "
                                     "itself to read it.")]
            else:
                out["notes"] = got
        else:
            out["notes"] = [_say(f"A {kind or 'file'} file has no text to show here: open "
                                 "the file itself.")]
    except Exception as exc:  # noqa: BLE001 - said in the payload and logged, never a 404
        logging.getLogger("operator_api.instruct").warning(
            "report view of a %s file unreadable: %s", kind, type(exc).__name__)
        out = {"title": title, "sections": [], "notes": [_say(
            f"This {kind or ''} file could not be read for this view ({type(exc).__name__}): "
            "open the file itself.")]}
    if not out["sections"] and not out["notes"]:
        out["notes"] = [_say("The file holds no text or table: open the file itself.")]
    return out


def kept_page(backend: Any, reader: Any, file_id: str) -> tuple[dict[str, Any], str]:
    """A made file's designed page (kept, filled) and its name, through the file's own door
    (``instruct_file``); a file made without one: 404 saying so."""
    _data, _kind, name = backend.instruct_file(reader, file_id)
    page = (backend._uploads().report(file_id) or {}).get("page")
    if not isinstance(page, dict) or page.get("kind") != "page":
        raise UserFacing("no_report", "This file was not made as a designed report: open "
                         "the file itself.", 404)
    return page, name


# the designed page, framed by the app (sandboxed, no scripts): its own content policy
# (inline styles and its embedded font only; nothing loads or runs), framed only by the
# app's own pages; deploy/Caddyfile carries the same for this path
CSP = ("default-src 'none'; style-src 'unsafe-inline'; font-src data:; img-src data:; "
       "frame-ancestors 'self'; base-uri 'none'; form-action 'none'")


def page_html(backend: Any, reader: Any, file_id: str, theme: str) -> tuple[str, dict[str, str]]:
    """The kept page for ``theme`` and its response headers; the data's own time is said on
    it (an old one says so)."""
    from operator_api import report_files
    kept, _name = kept_page(backend, reader, file_id)
    page = report_files.page_doc(kept, theme, now=dt.datetime.now(dt.timezone.utc))
    return page, {"Cache-Control": "no-store", "Content-Security-Policy": CSP,
                  "X-Frame-Options": "SAMEORIGIN"}


def page_file(backend: Any, reader: Any, file_id: str, fmt: str
              ) -> tuple[bytes, str, dict[str, str]]:
    """The kept page as a file of ``fmt`` (``report_files.make_page``), its media type and
    headers. A deck asked of a page without slides, or a PDF this server cannot print, is
    refused saying so (logged), never a different file."""
    from operating import report_pdf
    from operator_api import report_files
    from operating.instruct_files import MEDIA
    kept, name = kept_page(backend, reader, file_id)
    try:
        if fmt == "pptx" and not kept.get("deck"):
            raise UserFacing("no_deck", "This report was made without slides.", 404)
        data = report_files.make_page(fmt, kept)
    except report_pdf.PdfRefused as why:
        logging.getLogger("operator_api.instruct").warning("report pdf refused: %s", why)
        raise UserFacing("pdf_unavailable", "The PDF can't be made on this server right now; "
                         "use Print on the report page.", 503) from None
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", re.sub(r'[^A-Za-z0-9 ._()-]', "_", name)) or file_id
    return data, MEDIA.get(fmt, "application/octet-stream"), {
        "Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="{stem}.{fmt}"'}
