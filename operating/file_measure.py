"""What an edited file holds, for the Ask's file tools (``plx.edit_document``), so the model
can hold it against the person's own length or count and never claim what the file lacks:
the file's length measured from its bytes, exactly and cheaply (``measure``): a PDF's pages
(no page's text read), a deck's slides, a workbook's sheets with each one's last row, a
CSV's data rows, a Word file's words; its pages need a renderer, so they are
``not_measured``. Measuring never breaks the file (``made``: ``unreadable`` with why).
Evidence: isolated-fixture."""

from __future__ import annotations

import csv
import io
import re
from typing import Any
import zipfile


def _pdf(data: bytes, _name: str) -> dict[str, Any]:
    from integrations import document_understanding as du
    pages = du.pdf_page_count(data)
    return {"pages": pages} if pages is not None else {"not_measured": ["pages"]}


def _pptx(data: bytes, _name: str) -> dict[str, Any]:
    from operating import doc_edit
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {"slides": len(doc_edit._slide_parts(z))}


_ROW_AT = re.compile(rb'<(?:\w+:)?row\b[^>]*?\br="(\d+)"')


def _xlsx(data: bytes, _name: str) -> dict[str, Any]:
    """Each sheet's name and its last row that holds anything (title and header rows
    included): no cell is read."""
    from operating import doc_excel_ops as deo
    sheets = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        for entry in deo._workbook_sheets(z):
            xml = z.read(entry["target"]) if entry["target"] in names else b""
            last = 0
            for m in _ROW_AT.finditer(xml):
                last = int(m.group(1))
            sheets.append({"name": entry["name"], "last_row": last})
    return {"sheets": sheets}


def _csv(data: bytes, _name: str) -> dict[str, Any]:
    """The records after the first (its header), a quoted cell's line breaks inside its
    record."""
    text = data.decode("utf-8-sig", "replace")
    records = sum(1 for rec in csv.reader(io.StringIO(text, newline="")) if rec)
    return {"data_rows": max(records - 1, 0)}


def _words(data: bytes, name: str) -> dict[str, Any]:
    from operating import doc_edit
    out: dict[str, Any] = {"words": len(doc_edit.text_of(name, data).split())}
    if name.lower().endswith(".docx"):
        out["not_measured"] = ["pages"]   # pages need a renderer: never estimated
    return out


_MEASURES = {"pdf": _pdf, "pptx": _pptx, "xlsx": _xlsx, "csv": _csv}


def measure(kind: str, data: bytes, name: str = "") -> dict[str, Any]:
    """What the bytes of a ``kind`` file measure exactly (pages, slides, sheets, data rows
    or words). Raises what reading them raises (``made`` turns it into ``unreadable``)."""
    return _MEASURES.get(kind, _words)(data, name or f"file.{kind}")


def made(kind: str, data: bytes, *, name: str = "") -> dict[str, Any]:
    """The bytes' measures for a tool result (an edited copy's ``made``). Never raises: a
    file that cannot be measured says ``unreadable`` with why, and is still the file."""
    try:
        return measure(kind, data, name)
    except Exception as exc:  # guard-ok: measuring never fails the made file; the result says why
        return {"unreadable": f"{type(exc).__name__}: the file could not be measured"}


def note(field: str = "made") -> str:
    """The tool result's words for ``field`` (one definition for every file tool)."""
    return (f"{field} is what the file holds: its length measured from the file itself. "
            "If the "
            "person set a length, or a number of pages, slides, charts, tables or items, and "
            f"{field} does not match it, or you are about to say something about the file "
            f"that {field} contradicts (a chart or table it lacks, a length it does not "
            "have), make the file again to match, or say plainly what differs, before you "
            "answer.")
