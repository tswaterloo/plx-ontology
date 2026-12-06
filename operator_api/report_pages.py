"""Designed pages a person reads (``report_page``) as kept files: making the file
of the asked kind from a filled page and keeping the page beside it, the page's own export
links, and reading a kept page back through the file's own door (``instruct_file``).
Evidence: isolated-fixture (``operating/tests/test_report_layout.py``)."""
from __future__ import annotations

import datetime as dt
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
