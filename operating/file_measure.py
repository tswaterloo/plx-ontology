"""What a made or edited file holds, for the Ask's file tools (``plx.make_document``,
``plx.edit_document``), so the model can hold it against the person's own length or count
and never claim a chart or table the file lacks. Two sources, neither a guess from the
file's text:

* what was placed comes from the builders that drew it (``Placement``, filled by
  ``instruct_files.make``): each chart asked for, drawn or not and why (a heatmap, a
  coloured table or KPI tiles are drawn as a table; small multiples are one chart), and
  each table asked for with the rows it was placed with;
* the file's length is measured from its bytes, exactly and cheaply (``measure``): a PDF's
  pages (no page's text read), a deck's slides, a workbook's sheets with each one's last
  row, a CSV's data rows, a Word file's words; its pages need a renderer, so they are
  ``not_measured``.

``mismatch`` names only what the placement record says was asked for and not placed.
Measuring never breaks the made file (``made``: ``unreadable`` with why).
Evidence: isolated-fixture."""

from __future__ import annotations

import csv
import io
import re
from typing import Any, Mapping, Optional, Sequence
import zipfile

NOT_PLACED = "the file maker placed it nowhere"


class Placement:
    """What one file made holds (``instruct_files.make``): ``expect`` the charts and tables
    asked for (in the order ``make`` was given them; a file made again starts over), the
    builder marks each ``chart`` it drew or could not draw and each ``table`` it placed,
    and ``measure`` takes the made bytes' measures; ``made`` is the tool result's."""

    def __init__(self) -> None:
        self._charts: list[dict[str, Any]] = []
        self._tables: list[dict[str, Any]] = []
        self._measured: Optional[dict[str, Any]] = None

    def expect(self, charts: Sequence[Mapping[str, Any]],
               tables: Sequence[Mapping[str, Any]]) -> None:
        self._charts = [{"title": str(c.get("title") or ""), "drawn": False}
                        for c in charts]
        self._tables = [{"title": str(t.get("title") or ""), "placed": False}
                        for t in tables]
        self._measured = None

    def measure(self, kind: str, data: bytes) -> None:
        """The made bytes' measures (``made``: never raises)."""
        self._measured = made(kind, data)

    def made(self) -> dict[str, Any]:
        """What was placed and what the file measures; ``unreadable`` when it could not be
        measured."""
        if self._measured is None:
            return {"unreadable": "the file was not measured"}
        if "unreadable" in self._measured:
            return dict(self._measured)
        return {**self.record(), **self._measured}

    def chart(self, n: int, *, drawn: bool, as_table: bool = False, why: str = "") -> None:
        """Chart ``n`` (0-based) drawn (as a native chart, or ``as_table``: a coloured
        table or KPI tiles) or not drawn, with ``why``."""
        if not 0 <= n < len(self._charts) or self._charts[n]["drawn"]:
            return
        entry = self._charts[n]
        if drawn:
            entry.pop("why", None)
            entry.update(drawn=True, drawn_as="table" if as_table else "chart")
        else:
            entry["why"] = why or NOT_PLACED

    def table(self, n: int, rows: int) -> None:
        """Table ``n`` (0-based) placed with ``rows`` rows (its header not counted)."""
        if 0 <= n < len(self._tables):
            self._tables[n].update(placed=True, rows=int(rows))

    def record(self) -> dict[str, Any]:
        """``charts`` and ``tables`` as placed, and the ``mismatch`` of each asked for and
        not placed."""
        charts = [dict(c) if c["drawn"] else {**c, "why": c.get("why") or NOT_PLACED}
                  for c in self._charts]
        tables = [dict(t) if t["placed"] else {**t, "why": NOT_PLACED} for t in self._tables]
        mismatch = [f"chart {n} ({c['title'] or 'untitled'}) asked for, not drawn: {c['why']}"
                    for n, c in enumerate(charts, 1) if not c["drawn"]]
        mismatch += [f"table {n} ({t['title'] or 'untitled'}) asked for, not placed: {t['why']}"
                     for n, t in enumerate(tables, 1) if not t["placed"]]
        return {"charts": charts, "tables": tables, "mismatch": mismatch}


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
    """The bytes' measures for a tool result (an edited copy's ``made``; a made file's
    with its placement, ``Placement.made``). Never raises: a file that cannot be
    measured says ``unreadable`` with why, and is still the file made."""
    try:
        return measure(kind, data, name)
    except Exception as exc:  # guard-ok: measuring never fails the made file; the result says why
        return {"unreadable": f"{type(exc).__name__}: the file could not be measured"}


def note(field: str = "made") -> str:
    """The tool result's words for ``field`` (one definition for every file tool)."""
    return (f"{field} is what the file holds: its length measured from the file itself, "
            "and each chart and table asked for as the file maker drew or placed it. If the "
            "person set a length, or a number of pages, slides, charts, tables or items, and "
            f"{field} does not match it, or you are about to say something about the file "
            f"that {field} contradicts (a chart or table it lacks, a length it does not "
            "have), make the file again to match, or say plainly what differs, before you "
            "answer.")
