"""One edit of a document's own content, as a diff before anything is written: the general
document edit Ask prepares (``plx.edit_document``) over a SharePoint or OneDrive file.

``edit(name, data, change)`` takes the document's bytes as read and one change:

* ``{"find": ..., "replace": ...}`` in a Word document (``.docx``: the text of its
  paragraphs, headers and footers; a match may span runs: the runs it covers are cut
  so the text around it keeps its formatting) or a plain text file (``.txt``, ``.md``,
  ``.csv``: UTF-8);
* ``{"find": ..., "replace": ...}`` in a PowerPoint deck (``.pptx``: the text of its
  slides' shapes and tables, runs cut the same way; notes and masters are read, never
  edited);
* ``{"sheet": ..., "cell": "B7", "value": ...}`` in an Excel workbook (``.xlsx``): one
  existing cell's value (a number stays a number, text is written inline; a formula cell
  is refused, so is a cell the sheet does not hold).

* ``{"changes": [<change>, ...]}``: up to ``MAX_CHANGES`` of the changes above made in
  order on the one copy (every one must apply, or none is made), so a price and the totals
  it moves change together;
* ``{"fields": {<label>: <value>, ...}}`` in a Word form (``.docx``): each blank the label
  names filled, a blank being a ``Label: ____`` line, a content control, an empty table cell
  beside its label or, in a grid with a header row, the empty cell in a row under a column
  (labelled "<row> / <column>", like "pH / Result"); a label the form does not hold, or
  one naming a field that already holds a value, is refused with the form's blanks listed;
* ``redline(old, new)``: the newer Word document with every difference from the older one
  as Word tracked changes (deleted and inserted words), its own formatting kept.

An Excel cell the sheet does not hold yet is added (in its row, in column order); an ISO
date written into a cell formatted as a date is written as that date.

The text to find must occur exactly once (none or several: refused, never guessed). It
returns the new bytes and the diff the person confirms (``field``, ``before``, ``after``:
the paragraph or cell as it is and as it would be). Every other part of the file is copied
byte for byte. ``Refused`` says why in plain words. Nothing here reads or writes a system.
"""
from __future__ import annotations

from datetime import date, timedelta
from html import escape, unescape
import io
import re
from typing import Any, Mapping, Optional
import zipfile

TEXT_KINDS = {".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv"}
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
MAX_TEXT = 32_000
MAX_CHANGES = 500
MAX_FIELDS_LISTED = 250
MAX_EXCEL_ROWS = 5_000
MAX_EXCEL_COLS = 100
MAX_EXCEL_FORMULAS = 200
MAX_EXCEL_FORMULA_LEN = 500
_XML_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SAFE_EXCEL_FUNCS = frozenset({
    "SUM", "AVERAGE", "AVG", "COUNT", "COUNTA", "COUNTBLANK", "MIN", "MAX",
    "ROUND", "ROUNDUP", "ROUNDDOWN", "ABS", "IF", "IFERROR", "IFNA",
    "SUMIF", "SUMIFS", "COUNTIF", "COUNTIFS", "AVERAGEIF", "AVERAGEIFS",
    "SUBTOTAL", "PRODUCT", "MEDIAN", "INDEX", "MATCH", "VLOOKUP", "HLOOKUP",
    "XLOOKUP", "NPV", "IRR", "PMT", "AND", "OR", "NOT", "ISBLANK", "ISNUMBER",
    "MAXIFS", "MINIFS",
})
_FORBIDDEN_FORMULA = re.compile(
    r"[\[\]|\\]|(?:https?|ftp|file):|!cmd|\b(?:WEBSERVICE|HYPERLINK|IMPORTXML|IMPORTHTML|"
    r"IMPORTDATA|IMPORTRANGE|IMPORTFEED|EXEC|CALL|REGISTER|RTD|INDIRECT|INFO|CELL|"
    r"SQL\.REQUEST|DDE|CMD|POWERSHELL|SHELL|CUBEVALUE|CUBEMEMBER|CUBESET)\b",
    re.I,
)


class Refused(ValueError):
    pass


def kind_of(name: str) -> tuple[str, str]:
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext == ".docx":
        return ext, DOCX
    if ext == ".xlsx":
        return ext, XLSX
    if ext == ".pptx":
        return ext, PPTX
    if ext in TEXT_KINDS:
        return ext, TEXT_KINDS[ext]
    raise Refused(f"Only Word (.docx), Excel (.xlsx), PowerPoint (.pptx) and text files "
                  f"(.txt, .md, .csv) can be edited here, not {ext or 'this file'}.")


def _words(value: Any, what: str, empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not empty) or len(value) > MAX_TEXT \
            or "\x00" in value:
        raise Refused(f"The {what} must be text of up to {MAX_TEXT} characters.")
    return value


def _no_doubt(value: Any) -> Any:
    """A value written into a file without the chat answer's "(unverified)" mark."""
    from operating.doc_render import without_doubt_marks
    return without_doubt_marks(value) if isinstance(value, str) else value


def edit(name: str, data: bytes, change: Mapping[str, Any]) -> tuple[bytes, list[dict[str, Any]]]:
    ext, _kind = kind_of(name)
    change = {k: (_no_doubt(v) if k in ("replace", "value") else
                  {f: _no_doubt(x) for f, x in v.items()} if k == "fields"
                  and isinstance(v, Mapping) else v) for k, v in change.items()}
    if "changes" in change:
        many = change.get("changes")
        if set(change) != {"changes"} or not isinstance(many, list) or not many \
                or len(many) > MAX_CHANGES:
            raise Refused(f"changes is a list of 1 to {MAX_CHANGES} edits (each find and "
                          "replace, or sheet, cell and value), given alone.")
        diff: list[dict[str, Any]] = []
        for n, one in enumerate(many, 1):
            if not isinstance(one, Mapping) or {"changes", "fields"} & set(one):
                raise Refused(f"Change {n} is not one edit.")
            try:
                data, more = edit(name, data, one)
            except Refused as why:
                raise Refused(f"Change {n} of {len(many)}: {why} Nothing was changed.") \
                    from None
            diff += more
        return data, diff
    if "fields" in change:
        if set(change) != {"fields"} or not isinstance(change.get("fields"), Mapping):
            raise Refused("fields maps each blank's label to its value, given alone.")
        if ext != ".docx":
            raise Refused("Blanks are filled by label in a Word form; in Excel name the cell "
                          "(sheet, cell, value), elsewhere quote the text to replace.")
        return _fill(data, change["fields"])
    if any(k in change for k in ("add_sheet", "append_rows", "named_cells")):
        if ext != ".xlsx":
            raise Refused("add_sheet, append_rows and named_cells apply only to Excel (.xlsx) workbooks.")
        if "add_sheet" in change:
            if set(change) != {"add_sheet"}:
                raise Refused("add_sheet must be given alone (or as one entry in changes).")
            return _xlsx_add_sheet(data, change["add_sheet"])
        if "append_rows" in change:
            if set(change) != {"append_rows"}:
                raise Refused("append_rows must be given alone (or as one entry in changes).")
            return _xlsx_append_rows(data, change["append_rows"])
        if set(change) - {"named_cells", "sheet"}:
            raise Refused("named_cells maps each named range or cell ref to its value (with optional sheet).")
        return _xlsx_named_cells(data, change["named_cells"], sheet=change.get("sheet"))
    if ext == ".xlsx":
        if set(change) != {"sheet", "cell", "value"}:
            raise Refused("An Excel edit names the sheet, the cell and its new value "
                          "(or add_sheet, append_rows, or named_cells).")
        return _xlsx(data, change)
    if set(change) != {"find", "replace"}:
        raise Refused("A document edit names the text to find and its replacement.")
    find = _words(change["find"], "text to find")
    replace = _words(change["replace"], "replacement", empty=True)
    if ext == ".docx":
        return _docx(data, find, replace)
    if ext == ".pptx":
        return _pptx(data, find, replace)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("The file is not UTF-8 text.") from None
    count = text.count(find)
    _once(count, find)
    at = text.index(find)
    line_start = text.rfind("\n", 0, at) + 1
    line_end = text.find("\n", at + len(find))
    line_end = len(text) if line_end < 0 else line_end
    before = text[line_start:line_end]
    after = before.replace(find, replace, 1)
    new = text[:line_start] + after + text[line_end:]
    return new.encode("utf-8"), [{"field": f"line {text.count(chr(10), 0, at) + 1}",
                                  "before": before, "after": after}]


def text_of(name: str, data: bytes) -> str:
    """All the text of the document as a reader sees it (every paragraph of the body,
    headers and footers; every sheet name, shared and inline string and value; a text
    file whole), so the caller filters it before any part of it reaches the model.
    Raises ``Refused`` when it cannot be read whole (never half-filtered)."""
    ext, _kind = kind_of(name)
    if ext in TEXT_KINDS:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused("The file is not UTF-8 text.") from None
    out: list[str] = []
    with _open(data) as z:
        read = _word_parts(z, _NOTE_KINDS) if ext == ".docx" else {}
        if ext == ".pptx":
            _slide_parts(z)    # a deck with no slide part is refused, never read as empty
        for part in z.namelist():
            if ext == ".pptx" and part.startswith("ppt/") and part.endswith(".xml"):
                # every text a deck holds (slides, notes, masters, layouts, charts,
                # diagrams): what an edit may show is filtered with all of it
                xml = z.read(part).decode("utf-8", "replace")
                out += [unescape(t.group(2)) for t in _DECK_TEXT.finditer(xml)]
            elif part in read:
                xml = z.read(part).decode("utf-8", "replace")
                for para in _PARA.finditer(xml):
                    out.append("".join(unescape(r.group(2))
                                       for r in _RUN_TEXT.finditer(para.group(0))))
            elif ext == ".xlsx" and (part in ("xl/sharedStrings.xml", "xl/workbook.xml")
                                     or re.fullmatch(r"xl/(worksheets|comments)[^/]*/?.*\.xml",
                                                     part)):
                xml = z.read(part).decode("utf-8", "replace")
                out += [unescape(t) for t in re.findall(r"<(?:t|v)(?:\s[^>]*)?>(.*?)</(?:t|v)>",
                                                        xml, re.S)]
                out += [unescape(n) for n in re.findall(r'<sheet\s[^>]*name="([^"]*)"', xml)]
    return "\n".join(out)


def _once(count: int, find: str) -> None:
    if count == 0:
        raise Refused(f"\"{find[:80]}\" is not in the document as read.")
    if count > 1:
        raise Refused(f"\"{find[:80]}\" occurs {count} times: quote more of it so it is "
                      "one place.")


def _rezip(data: bytes, parts: Mapping[str, bytes]) -> bytes:
    """The package with ``parts`` replaced, every other entry copied as it was."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, \
            zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            body = parts.get(info.filename, None)
            dst.writestr(info, src.read(info.filename) if body is None else body)
    return out.getvalue()


def _open(data: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise Refused("The file is not a readable Office document.") from None


_PARA = re.compile(r"<w:p[ >].*?</w:p>|<w:p/>", re.S)
_RUN_TEXT = re.compile(r"(<w:t(?:\s[^>]*)?>)(.*?)(</w:t>)", re.S)
_DOCX_PARTS = re.compile(r"word/(document|header\d*|footer\d*)\.xml")
_NOTES_PARTS = re.compile(r"word/(footnotes|endnotes|comments)\.xml")
# A Word package names its parts in [Content_Types].xml: the main document is not always
# word/document.xml (live 11-18: "Status Report IRAP - PETRA - #8, May 2022.docx" keeps
# its body in word/document2.xml, so every edit of it was refused as "not in the
# document" and its text read as empty).
_WP = "application/vnd.openxmlformats-officedocument.wordprocessingml."
_PART_KINDS = {_WP + "document.main+xml": "main", _WP + "template.main+xml": "main",
               "application/vnd.ms-word.document.macroEnabled.main+xml": "main",
               "application/vnd.ms-word.template.macroEnabledTemplate.main+xml": "main",
               _WP + "header+xml": "header", _WP + "footer+xml": "footer"}
_NOTE_KINDS = {_WP + "footnotes+xml": "footnotes", _WP + "endnotes+xml": "endnotes",
               _WP + "comments+xml": "comments"}
_OVERRIDE = re.compile(r"<Override\s[^>]*/?>")


def _word_parts(z: zipfile.ZipFile, more: Mapping[str, str] = {}) -> dict[str, str]:
    """part name -> kind (``main``, ``header``, ``footer`` and the ``more`` kinds) of every
    text part of a Word package, as its [Content_Types].xml names them; a package without
    one: the usual names. Refused when no main document part is found (its text could not
    be read whole)."""
    kinds = {**_PART_KINDS, **more}
    names = set(z.namelist())
    parts: dict[str, str] = {}
    if "[Content_Types].xml" in names:
        types = z.read("[Content_Types].xml").decode("utf-8", "replace")
        for tag in _OVERRIDE.finditer(types):
            attrs = dict(re.findall(r'([\w:]+)="([^"]*)"', tag.group(0)))
            part = unescape(attrs.get("PartName", "")).lstrip("/")
            kind = kinds.get(unescape(attrs.get("ContentType", "")).strip())
            if kind is not None and part in names:
                parts[part] = kind
    if not parts:
        for part in names:
            if _DOCX_PARTS.fullmatch(part):
                parts[part] = "main" if part == "word/document.xml" else part[5:11]
            elif more and _NOTES_PARTS.fullmatch(part):
                parts[part] = part[5:-4]
    if "main" not in parts.values():
        raise Refused("The Word document's text could not be found in the file.")
    return parts


def _replace_once(xml: Mapping[str, str], para_re: re.Pattern[str],
                  run_re: re.Pattern[str], find: str, replace: str, *, preserve: bool
                  ) -> tuple[str, str, str, str]:
    """(part, its new XML, the paragraph's text before, after) for the one paragraph of
    ``xml`` (part -> XML) whose runs' text holds ``find``; the first run the match covers
    carries the replacement, the text before and after it stays in its own run (its
    formatting kept). ``preserve``: Word's ``xml:space`` on a run whose text now starts
    or ends with a space."""
    hits = []
    for part, text in xml.items():
        for para in para_re.finditer(text):
            runs = list(run_re.finditer(para.group(0)))
            words = "".join(unescape(r.group(2)) for r in runs)
            hits += [(part, para, runs, words)] * words.count(find)
    _once(len(hits), find)
    part, para, runs, words = hits[0]
    start = words.index(find)
    end = start + len(find)
    out, pos, offset = [], 0, 0
    body = para.group(0)
    for r in runs:
        piece = unescape(r.group(2))
        lo, hi = offset, offset + len(piece)
        offset = hi
        if hi <= start or lo >= end:
            continue
        keep = (piece[:start - lo] if lo < start else "") + (replace if not out else "") \
            + (piece[end - lo:] if hi > end else "")
        opening = r.group(1)
        if preserve and keep != keep.strip() and "xml:space" not in opening:
            opening = opening[:-1] + ' xml:space="preserve">'
        out.append(body[pos:r.start()] + opening + escape(keep, quote=False) + r.group(3))
        pos = r.end()
    new_para = "".join(out) + body[pos:]
    text = xml[part]
    return part, text[:para.start()] + new_para + text[para.end():], words, \
        words[:start] + replace + words[end:]


def _docx(data: bytes, find: str, replace: str) -> tuple[bytes, list[dict[str, Any]]]:
    with _open(data) as z:
        kinds = _word_parts(z)
        xml = {n: z.read(n).decode("utf-8") for n in sorted(kinds)}
    part, xml_new, words, after = _replace_once(xml, _PARA, _RUN_TEXT, find, replace,
                                                preserve=True)
    return _rezip(data, {part: xml_new.encode("utf-8")}), [
        {"field": "paragraph" if kinds[part] == "main" else part.split("/")[-1][:-4],
         "before": words, "after": after}]


# A deck's paragraphs and runs (DrawingML: ``<a:p>``, ``<a:t>``; ``<a:tbl>``, ``<a:tab>``
# and the like are other elements), and every text a deck part holds (``<a:t>`` and a
# chart's ``<c:v>``/``<c:t>``).
_DECK_PARA = re.compile(r"<a:p[ >].*?</a:p>|<a:p/>", re.S)
_DECK_RUN = re.compile(r"(<a:t(?:\s[^>]*)?>)(.*?)(</a:t>)", re.S)
_DECK_TEXT = re.compile(r"<(a:t|c:v|c:t)(?:\s[^>]*)?>(.*?)</\1>", re.S)
_SLIDE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"


def _slide_parts(z: zipfile.ZipFile) -> dict[str, int]:
    """slide part -> its number in the deck's own order (``sldIdLst``); a slide the list
    does not name is numbered after the listed ones. Refused when the deck has none."""
    names = set(z.namelist())
    slides: list[str] = []
    if "[Content_Types].xml" in names:
        types = z.read("[Content_Types].xml").decode("utf-8", "replace")
        for tag in _OVERRIDE.finditer(types):
            attrs = dict(re.findall(r'([\w:]+)="([^"]*)"', tag.group(0)))
            part = unescape(attrs.get("PartName", "")).lstrip("/")
            if unescape(attrs.get("ContentType", "")).strip() == _SLIDE and part in names:
                slides.append(part)
    if not slides:
        slides = [n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
    if not slides:
        raise Refused("The PowerPoint deck's slides could not be found in the file.")
    order: list[str] = []
    try:
        deck = z.read("ppt/presentation.xml").decode("utf-8", "replace")
        rels = z.read("ppt/_rels/presentation.xml.rels").decode("utf-8", "replace")
        target = {}
        for rel in re.finditer(r"<Relationship\s[^>]*/?>", rels):
            ra = dict(re.findall(r'([\w:]+)="([^"]*)"', rel.group(0)))
            path = ra.get("Target", "").lstrip("/")
            target[ra.get("Id")] = path if path.startswith("ppt/") else "ppt/" + path
        for tag in re.finditer(r"<p:sldId\s[^>]*/?>", deck):
            rid = dict(re.findall(r'([\w:]+)="([^"]*)"', tag.group(0))).get("r:id")
            if target.get(rid) in slides and target[rid] not in order:
                order.append(target[rid])
    except KeyError:
        pass
    order += sorted(set(slides) - set(order),
                    key=lambda n: int(re.sub(r"\D", "", n.rsplit("/", 1)[-1]) or 0))
    return {part: number for number, part in enumerate(order, 1)}


def _pptx(data: bytes, find: str, replace: str) -> tuple[bytes, list[dict[str, Any]]]:
    with _open(data) as z:
        numbers = _slide_parts(z)
        xml = {n: z.read(n).decode("utf-8") for n in sorted(numbers, key=numbers.get)}
    part, xml_new, words, after = _replace_once(xml, _DECK_PARA, _DECK_RUN, find, replace,
                                                preserve=False)
    return _rezip(data, {part: xml_new.encode("utf-8")}), [
        {"field": f"slide {numbers[part]}", "before": words, "after": after}]


_CELL = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
_NUMBER = re.compile(r"^-?(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,10})?$")


def _sheet_part(z: zipfile.ZipFile, sheet: str) -> str:
    book = z.read("xl/workbook.xml").decode("utf-8")
    rels = z.read("xl/_rels/workbook.xml.rels").decode("utf-8")
    for tag in re.finditer(r"<sheet\s[^>]*/?>", book):
        attrs = dict(re.findall(r'([\w:]+)="([^"]*)"', tag.group(0)))
        if unescape(attrs.get("name", "")) == sheet:
            rid = attrs.get("r:id")
            for rel in re.finditer(r"<Relationship\s[^>]*/?>", rels):
                ra = dict(re.findall(r'([\w:]+)="([^"]*)"', rel.group(0)))
                if ra.get("Id") == rid:
                    target = ra.get("Target", "").lstrip("/")
                    return target if target.startswith("xl/") else "xl/" + target
    raise Refused(f"The workbook has no sheet named \"{sheet[:60]}\".")


def _xlsx(data: bytes, change: Mapping[str, Any]) -> tuple[bytes, list[dict[str, Any]]]:
    sheet = _words(change.get("sheet"), "sheet name")
    cell = str(change.get("cell") or "").upper()
    if not _CELL.fullmatch(cell):
        raise Refused("Name the cell like B7.")
    value = change.get("value")
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise Refused("A cell's new value is a number or text.")
    with _open(data) as z:
        part = _sheet_part(z, sheet)
        xml = z.read(part).decode("utf-8")
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            sst = z.read("xl/sharedStrings.xml").decode("utf-8")
            shared = ["".join(unescape(t) for t in re.findall(r"<t(?:\s[^>]*)?>(.*?)</t>", si, re.S))
                      for si in re.findall(r"<si>(.*?)</si>", sst, re.S)]
    found = list(re.finditer(rf'<c\s[^>]*\br="{cell}"[^>]*?(?:/>|>.*?</c>)', xml, re.S))
    if not found and re.search(r"<sheetData", xml):
        # a cell the sheet does not hold yet: added in its row, in column order
        from operating import doc_fill
        try:
            xml = doc_fill._put_cell(xml.encode("utf-8"), cell, "").decode("utf-8")
        except doc_fill.FillRefused:
            raise Refused(f"The sheet has no place for cell {cell}.") from None
        found = list(re.finditer(rf'<c\s[^>]*\br="{cell}"[^>]*?(?:/>|>.*?</c>)', xml, re.S))
    if len(found) != 1:
        raise Refused(f"The sheet holds no cell {cell} to change.")
    old = found[0].group(0)
    if "<f>" in old or "<f " in old:
        raise Refused(f"{cell} holds a formula: change the cells it reads instead.")
    attrs = re.match(r"<c(\s[^>]*?)(/?)>", old).group(1)  # type: ignore[union-attr]
    kind = re.search(r'\bt="([^"]*)"', attrs)
    v = re.search(r"<v>(.*?)</v>", old, re.S)
    if kind and kind.group(1) == "s" and v:
        before: Any = shared[int(v.group(1))] if int(v.group(1)) < len(shared) else None
    elif kind and kind.group(1) == "inlineStr":
        before = "".join(unescape(t) for t in re.findall(r"<t(?:\s[^>]*)?>(.*?)</t>", old, re.S))
    else:
        before = unescape(v.group(1)) if v else None
    keep = re.sub(r'\s+t="[^"]*"', "", attrs)
    text = str(value)
    style = re.search(r'\bs="(\d+)"', attrs)
    day = _ISO_DAY.fullmatch(text.strip()) if isinstance(value, str) else None
    if day and style and _date_style(data, int(style.group(1))):
        try:
            serial = (date(int(day.group(1)), int(day.group(2)), int(day.group(3)))
                      - date(1899, 12, 30)).days
        except ValueError:
            raise Refused(f"{text} is not a date.") from None
        new = f"<c{keep}><v>{serial}</v></c>"
        xml_new = xml[:found[0].start()] + new + xml[found[0].end():]
        return _rezip(data, {part: xml_new.encode("utf-8")}), [
            {"field": f"{sheet}!{cell}", "before": _shown_date(data, before, style),
             "after": text.strip()}]
    if isinstance(value, (int, float)) or _NUMBER.fullmatch(text):
        if not _NUMBER.fullmatch(text):
            raise Refused("That number cannot be written exactly.")
        new = f"<c{keep}><v>{text}</v></c>"
    else:
        text = _words(text, "cell text", empty=True)
        new = f'<c{keep} t="inlineStr"><is><t xml:space="preserve">' \
              f"{escape(text, quote=False)}</t></is></c>"
    xml_new = xml[:found[0].start()] + new + xml[found[0].end():]
    return _rezip(data, {part: xml_new.encode("utf-8")}), [
        {"field": f"{sheet}!{cell}", "before": before, "after": value}]


def _clean_excel_scalar(value: Any, what: str) -> Any:
    """Validate and clean one cell scalar for structured Excel ops: rejects non-scalars,
    oversized text, and NUL bytes; strips XML control chars, doubt marks, and card numbers."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            raise Refused(f"The {what} cannot be NaN or infinity.")
        return value
    if not isinstance(value, str):
        raise Refused(f"The {what} must be text, a number, a boolean, or empty.")
    if len(value) > MAX_TEXT or "\x00" in value:
        raise Refused(f"The {what} must be text of up to {MAX_TEXT} characters with no NUL bytes.")
    from operating.card_text import mask_served
    cleaned = _XML_CTRL.sub("", str(_no_doubt(value)))
    return mask_served(cleaned)


def _validate_excel_formula(expr: Any, target: Any, *, allow_placeholders: bool = False) -> str:
    """Allow only safe arithmetic/aggregation formulas in ``add_sheet.formulas``."""
    if not isinstance(expr, str):
        raise Refused(f"Formula for {target!r} must be text.")
    from operating.card_text import mask_served
    text = mask_served(str(_no_doubt(expr))).strip()
    if not text or len(text) > MAX_EXCEL_FORMULA_LEN or "\n" in text or "\r" in text \
            or _XML_CTRL.search(text):
        raise Refused(f"Formula for {target!r} is empty, too long, or contains control characters.")
    if _FORBIDDEN_FORMULA.search(text):
        raise Refused(f"Formula for {target!r} uses a disallowed function or external reference.")
    body = text[1:].strip() if text.startswith("=") else text
    if not body:
        raise Refused(f"Formula for {target!r} is empty.")
    # Allow bare aggregate shorthand (SUM, AVERAGE, AVG, COUNT, MIN, MAX) or validated expressions.
    if body.upper() in ("SUM", "AVERAGE", "AVG", "COUNT", "MIN", "MAX"):
        return body.upper()
    if allow_placeholders:
        probe = body.replace("{col}", "A").replace("{first}", "2").replace("{last}", "2")
        if "{" in probe or "}" in probe:
            raise Refused(f"Formula for {target!r} contains unsupported brace syntax.")
    else:
        if "{" in body or "}" in body:
            raise Refused(f"Formula for {target!r} contains unsupported brace syntax.")
    for fn in re.findall(r"([A-Za-z_][A-Za-z0-9_.]*)\s*\(", body):
        if fn.upper() not in _SAFE_EXCEL_FUNCS:
            raise Refused(f"Formula function {fn!r} is not allowed in workbook edits.")
    return text


def _clean_excel_rows(raw_rows: Any, *, max_rows: int = MAX_EXCEL_ROWS) -> list[Any]:
    if not isinstance(raw_rows, list):
        raise Refused("rows must be a list of row lists or objects.")
    if len(raw_rows) > max_rows:
        raise Refused(f"At most {max_rows:,} rows may be written in one workbook edit.")
    cleaned_rows: list[Any] = []
    for r_idx, row in enumerate(raw_rows, 1):
        if isinstance(row, Mapping):
            if len(row) > MAX_EXCEL_COLS:
                raise Refused(f"Row {r_idx} exceeds {MAX_EXCEL_COLS} columns.")
            cleaned_rows.append({
                str(_clean_excel_scalar(str(k), f"row {r_idx} key")): _clean_excel_scalar(v, f"row {r_idx} cell")
                for k, v in row.items()
            })
        elif isinstance(row, list):
            if len(row) > MAX_EXCEL_COLS:
                raise Refused(f"Row {r_idx} exceeds {MAX_EXCEL_COLS} columns.")
            cleaned_rows.append([_clean_excel_scalar(v, f"row {r_idx} cell") for v in row])
        else:
            raise Refused(f"Row {r_idx} must be a list of values or a column-to-value object.")
    return cleaned_rows


def _xlsx_add_sheet(data: bytes, spec: Any) -> tuple[bytes, list[dict[str, Any]]]:
    from operating import doc_excel_ops as deo
    allowed = {"name", "headers", "rows", "title", "formulas", "number_formats", "if_exists"}
    if not isinstance(spec, Mapping) or set(spec) - allowed:
        raise Refused("add_sheet takes name, headers, rows, and optional title, formulas, number_formats, if_exists.")
    raw_name = spec.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip() or "\x00" in raw_name:
        raise Refused("add_sheet.name must be a non-empty sheet name.")
    sheet_name = str(_clean_excel_scalar(raw_name, "sheet name")).strip()
    if not sheet_name:
        raise Refused("add_sheet.name must be a non-empty sheet name.")

    raw_rows = spec.get("rows") if spec.get("rows") is not None else []
    cleaned_rows = _clean_excel_rows(raw_rows)

    raw_headers = spec.get("headers")
    cleaned_headers: list[str] = []
    if raw_headers is not None:
        if not isinstance(raw_headers, list) or len(raw_headers) > MAX_EXCEL_COLS:
            raise Refused(f"add_sheet.headers must be a list of up to {MAX_EXCEL_COLS} column names.")
        cleaned_headers = [str(_clean_excel_scalar(str(h), "column header")) for h in raw_headers]
    elif cleaned_rows and isinstance(cleaned_rows[0], Mapping):
        cleaned_headers = list(cleaned_rows[0].keys())
    if not cleaned_headers:
        raise Refused("add_sheet requires at least one column header.")

    title = spec.get("title")
    cleaned_title: Optional[str] = None
    if title is not None:
        cleaned_title = str(_clean_excel_scalar(title, "sheet title"))

    cleaned_formulas: Optional[dict[str, str]] = None
    if spec.get("formulas") is not None:
        raw_formulas = spec["formulas"]
        if not isinstance(raw_formulas, Mapping) or len(raw_formulas) > MAX_EXCEL_FORMULAS:
            raise Refused(f"add_sheet.formulas must be an object with at most {MAX_EXCEL_FORMULAS} entries.")
        cleaned_formulas = {}
        for fk, fv in raw_formulas.items():
            key_str = str(_clean_excel_scalar(str(fk), "formula target")).strip()
            if not key_str:
                raise Refused("Formula target cannot be empty.")
            is_cell_ref = bool(deo._CELL_REF_RE.fullmatch(key_str))
            if is_cell_ref:
                c_idx, r_num = deo._parse_cell_ref(key_str)
                if not (0 <= c_idx < MAX_EXCEL_COLS) or not (1 <= r_num <= MAX_EXCEL_ROWS + 10):
                    raise Refused(
                        f"Formula target {key_str!r} exceeds workbook bounds "
                        f"(at most {MAX_EXCEL_COLS} columns and {MAX_EXCEL_ROWS + 10} rows)."
                    )
            elif re.fullmatch(r"[A-Za-z]{1,3}", key_str) and key_str not in cleaned_headers:
                if not (0 <= deo._col_index(key_str) < MAX_EXCEL_COLS):
                    raise Refused(f"Formula column {key_str!r} exceeds {MAX_EXCEL_COLS} columns.")
            cleaned_formulas[key_str] = _validate_excel_formula(
                fv, key_str, allow_placeholders=not is_cell_ref
            )

    cleaned_fmts: Optional[dict[str, str]] = None
    if spec.get("number_formats") is not None:
        raw_fmts = spec["number_formats"]
        if not isinstance(raw_fmts, Mapping) or len(raw_fmts) > MAX_EXCEL_COLS:
            raise Refused(f"add_sheet.number_formats must be an object with at most {MAX_EXCEL_COLS} entries.")
        cleaned_fmts = {
            str(_clean_excel_scalar(str(k), "format key")): str(_clean_excel_scalar(str(v), "number format"))
            for k, v in raw_fmts.items()
        }

    if_exists = str(spec.get("if_exists") or "error")
    if if_exists not in ("error", "rename", "replace"):
        raise Refused("add_sheet.if_exists must be 'error', 'rename', or 'replace'.")

    def _post_expand_validate(expanded_body: str, target: Any) -> None:
        try:
            _validate_excel_formula(expanded_body, target, allow_placeholders=False)
        except Refused as err:
            raise deo.ExcelOpError(str(err)) from None

    try:
        before_meta = deo.inspect_workbook(data)
        new_bytes = deo.add_sheet_to_workbook(
            data,
            sheet_name,
            cleaned_headers,
            cleaned_rows,
            title=cleaned_title,
            formulas=cleaned_formulas,
            number_formats=cleaned_fmts,
            if_exists=if_exists,
            allow_raw_formulas=False,
            formula_validator=_post_expand_validate,
        )
        after_meta = deo.inspect_workbook(new_bytes)
    except deo.ExcelOpError as err:
        raise Refused(str(err)) from None

    before_names = {s["name"].lower(): s for s in before_meta["sheets"]}
    added_sheet = next(
        (s for s in after_meta["sheets"] if s["name"].lower() not in before_names),
        next((s for s in after_meta["sheets"] if s["name"].lower() == deo.sanitize_sheet_name(sheet_name).lower()), None),
    )
    final_name = added_sheet["name"] if added_sheet else deo.sanitize_sheet_name(sheet_name)
    prev = before_names.get(final_name.lower())
    before_text = f"existing sheet ({prev['row_count']} rows)" if prev else None
    formula_note = f", {len(cleaned_formulas)} formulas" if cleaned_formulas else ""
    after_text = (
        f"{'replaced' if prev else 'added'} sheet '{final_name}' "
        f"({len(cleaned_headers)} columns, {len(cleaned_rows)} rows{formula_note})"
    )
    return new_bytes, [{"field": f"sheet:{final_name}", "before": before_text, "after": after_text}]


def _xlsx_append_rows(data: bytes, spec: Any) -> tuple[bytes, list[dict[str, Any]]]:
    from operating import doc_excel_ops as deo
    allowed = {"sheet", "rows", "match_headers", "create_if_missing", "headers", "number_formats"}
    if not isinstance(spec, Mapping) or set(spec) - allowed:
        raise Refused("append_rows takes sheet and rows (and optional match_headers, create_if_missing, headers, number_formats).")
    raw_sheet = spec.get("sheet")
    if not isinstance(raw_sheet, str) or not raw_sheet.strip() or "\x00" in raw_sheet:
        raise Refused("append_rows.sheet must be a non-empty sheet name.")
    sheet_name = str(_clean_excel_scalar(raw_sheet, "sheet name")).strip()
    cleaned_rows = _clean_excel_rows(spec.get("rows"))
    if not cleaned_rows:
        raise Refused("append_rows.rows must contain at least one row.")
    match_headers = bool(spec.get("match_headers", True))
    create_if_missing = bool(spec.get("create_if_missing", False))
    cleaned_headers: Optional[list[str]] = None
    if spec.get("headers") is not None:
        raw_h = spec["headers"]
        if not isinstance(raw_h, list) or len(raw_h) > MAX_EXCEL_COLS:
            raise Refused(f"append_rows.headers must be a list of up to {MAX_EXCEL_COLS} column names.")
        cleaned_headers = [str(_clean_excel_scalar(str(h), "column header")) for h in raw_h]
    cleaned_fmts: Optional[dict[str, str]] = None
    if spec.get("number_formats") is not None:
        raw_fmts = spec["number_formats"]
        if not isinstance(raw_fmts, Mapping) or len(raw_fmts) > MAX_EXCEL_COLS:
            raise Refused(f"append_rows.number_formats must be an object with at most {MAX_EXCEL_COLS} entries.")
        cleaned_fmts = {
            str(_clean_excel_scalar(str(k), "format key")): str(_clean_excel_scalar(str(v), "number format"))
            for k, v in raw_fmts.items()
        }

    try:
        before_meta = deo.inspect_workbook(data)
        prev_sheet = next(
            (s for s in before_meta["sheets"] if s["name"] == sheet_name),
            next((s for s in before_meta["sheets"] if s["name"].lower() == sheet_name.lower()), None),
        )
        new_bytes = deo.append_rows_to_sheet(
            data,
            sheet_name,
            cleaned_rows,
            match_headers=match_headers,
            create_if_missing=create_if_missing,
            headers=cleaned_headers,
            number_formats=cleaned_fmts,
            allow_raw_formulas=False,
        )
        after_meta = deo.inspect_workbook(new_bytes)
    except deo.ExcelOpError as err:
        raise Refused(str(err)) from None

    after_sheet = next(
        (s for s in after_meta["sheets"] if s["name"] == sheet_name),
        next((s for s in after_meta["sheets"] if s["name"].lower() == sheet_name.lower()), None),
    )
    resolved_name = after_sheet["name"] if after_sheet else sheet_name
    before_count = prev_sheet["row_count"] if prev_sheet else 0
    after_count = after_sheet["row_count"] if after_sheet else (before_count + len(cleaned_rows))
    return new_bytes, [{
        "field": f"{resolved_name} (append)",
        "before": f"{before_count} rows" if prev_sheet else None,
        "after": f"{after_count} rows (+{len(cleaned_rows)} appended)",
    }]


def _xlsx_named_cells(data: bytes, raw_updates: Any, *, sheet: Any = None
                      ) -> tuple[bytes, list[dict[str, Any]]]:
    from operating import doc_excel_ops as deo
    if not isinstance(raw_updates, Mapping) or not raw_updates or len(raw_updates) > MAX_CHANGES:
        raise Refused(f"named_cells must be an object with 1 to {MAX_CHANGES} entries.")
    sheet_name: Optional[str] = None
    if sheet is not None:
        if not isinstance(sheet, str) or not sheet.strip() or "\x00" in sheet:
            raise Refused("sheet must be a non-empty sheet name.")
        sheet_name = str(_clean_excel_scalar(sheet, "sheet name")).strip()

    cleaned_updates: dict[str, Any] = {}
    for k, v in raw_updates.items():
        if not isinstance(k, str) or not k.strip() or "\x00" in k:
            raise Refused("Each named_cells key must be a non-empty name or cell reference.")
        key = _XML_CTRL.sub("", k).strip()
        cleaned_updates[key] = _clean_excel_scalar(v, f"cell {key!r}")

    # Capture current values before update for accurate before/after diff entries.
    before_values: dict[str, tuple[str, Any]] = {}
    try:
        with deo._open_zip(data) as zf:
            sheets = deo._workbook_sheets(zf)
            by_name = {s["name"]: s for s in sheets}
            by_lower = {s["name"].lower(): s for s in sheets}
            defined = deo._defined_names(zf)
            defined_lower = {k.lower(): v for k, v in defined.items()}
            shared = deo._shared_strings(zf)
            grids: dict[str, dict[int, dict[int, dict[str, Any]]]] = {}
            for key in cleaned_updates:
                target_sheet: Optional[str] = None
                cell_ref = ""
                if key in defined:
                    target_sheet, cell_ref = deo._parse_sheet_and_cell(defined[key])
                elif key.lower() in defined_lower:
                    target_sheet, cell_ref = deo._parse_sheet_and_cell(defined_lower[key.lower()])
                elif "!" in key:
                    target_sheet, cell_ref = deo._parse_sheet_and_cell(key)
                elif sheet_name and deo._CELL_REF_RE.fullmatch(key):
                    target_sheet, cell_ref = sheet_name, key.replace("$", "").upper()
                if not target_sheet:
                    target_sheet = sheet_name or (sheets[0]["name"] if sheets else None)
                entry = (by_name.get(target_sheet) or by_lower.get(target_sheet.lower())) if target_sheet else None
                prev_val: Any = None
                label = f"{key} ({target_sheet}!{cell_ref})" if (
                    key in defined or key.lower() in defined_lower
                ) and target_sheet and cell_ref else (
                    f"{target_sheet}!{cell_ref}" if target_sheet and cell_ref else key
                )
                if entry is not None and cell_ref and deo._CELL_REF_RE.fullmatch(cell_ref):
                    part = entry["target"]
                    if part not in grids and part in zf.namelist():
                        grids[part] = deo._read_sheet_grid(zf.read(part).decode("utf-8"), shared)[0]
                    c_idx, r_num = deo._parse_cell_ref(cell_ref)
                    prev_val = (grids.get(part) or {}).get(r_num, {}).get(c_idx, {}).get("value")
                before_values[key] = (label, prev_val)

        new_bytes = deo.update_named_cells(
            data,
            cleaned_updates,
            sheet_name=sheet_name,
            allow_formula_overwrite=False,
            allow_raw_formulas=False,
        )
    except deo.ExcelOpError as err:
        raise Refused(str(err)) from None

    diff = [
        {"field": before_values[k][0], "before": before_values[k][1], "after": v}
        for k, v in cleaned_updates.items()
    ]
    return new_bytes, diff


_ISO_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DATE_IDS = set(range(14, 23)) | set(range(45, 48))


def _date_style(data: bytes, index: int) -> bool:
    """Whether cell format ``index`` of the workbook shows a date (a built-in date format,
    or a custom code of day, month or year parts)."""
    with _open(data) as z:
        if "xl/styles.xml" not in z.namelist():
            return False
        styles = z.read("xl/styles.xml").decode("utf-8", "replace")
    codes = {m.group(1): unescape(m.group(2)) for m in re.finditer(
        r'<numFmt\s[^>]*numFmtId="(\d+)"[^>]*formatCode="([^"]*)"', styles)}
    xfs = re.search(r"<cellXfs[^>]*>(.*?)</cellXfs>", styles, re.S)
    if xfs is None:
        return False
    found = re.findall(r"<xf\b[^>]*?(?:/>|>.*?</xf>)", xfs.group(1), re.S)
    if index >= len(found):
        return False
    fmt = re.search(r'numFmtId="(\d+)"', found[index])
    if fmt is None:
        return False
    if int(fmt.group(1)) in _DATE_IDS:
        return True
    code = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", codes.get(fmt.group(1), "")).lower()
    return bool(code) and bool(re.search(r"[dy]", code) or re.search(r"m{3,}", code)) \
        and not re.search(r"[0#]", code)


def _shown_date(data: bytes, before: Any, style: Any) -> Any:
    try:
        return (date(1899, 12, 30) + timedelta(days=int(float(before)))).isoformat()
    except (TypeError, ValueError, OverflowError):
        return before


# -- a Word form's blanks, by label

def _form(data: bytes) -> tuple[Any, list[tuple[str, str, str]]]:
    """The Word form's writer and its blanks: (field id, label, current value). The blanks
    ``doc_fill`` finds outside tables (``Label: ____`` lines, content controls, legacy
    fields), and every empty table cell with a label beside it, above it or, in a grid
    whose first row is a header, its row's first cell and its column's header."""
    from operating import doc_fill as df
    try:
        terms = df.load_terms()
        doc = df.open_document(data, terms)
    except df.FillRefused as why:
        raise Refused("The form's blanks could not be read (" + why.code + ").") from None
    if doc.kind != "docx":
        raise Refused("Only a Word form's blanks are filled by label.")
    found = [(f.field_id, f.label, f.current) for f in doc.fields()
             if not f.field_id.startswith("docx:t")]
    W = df._W
    in_controls = {id(p) for sdt in doc.root.iter(W + "sdt") for p in sdt.iter(W + "p")}
    for t_n, table in enumerate(doc.root.iter(W + "tbl")):
        rows = [tr.findall(W + "tc") for tr in table.findall(W + "tr")]
        texts = [[" ".join(df._text(c).split()) for c in row] for row in rows]
        full = [all(t and not df._blank(t) for t in row) for row in texts]
        for r, row in enumerate(rows):
            # a grid (3 columns or more): its header is the nearest full row above
            head = next((h for h in range(r - 1, -1, -1) if full[h]
                         and len(texts[h]) == len(row)), None) if len(row) >= 3 else None
            for c, cell in enumerate(row):
                if not df._blank(texts[r][c]) or any(id(p) in in_controls
                                                     for p in cell.iter(W + "p")):
                    continue
                if head is not None and c > 0 and not df._blank(texts[r][0]):
                    label = f"{texts[r][0]} / {texts[head][c]}"
                elif c > 0 and not df._blank(texts[r][c - 1]):
                    label = texts[r][c - 1]
                elif r > 0 and c < len(texts[r - 1]) and not df._blank(texts[r - 1][c]):
                    label = texts[r - 1][c]
                else:
                    continue
                fid = f"docx:t{t_n}:r{r}:c{c}"
                doc.setters[fid] = lambda v, cell=cell: df._set_text(cell, v)
                found.append((fid, label.rstrip(": ")[:df.MAX_LABEL], ""))
    return doc, found


def form_blanks(data: bytes) -> list[dict[str, str]]:
    """A Word form's blanks as the model sees them: label, and the value it already holds."""
    return [{"label": label, **({"holds": current} if current else {})}
            for _fid, label, current in _form(data)[1]]


def _fill(data: bytes, wanted: Mapping[str, Any]) -> tuple[bytes, list[dict[str, Any]]]:
    from operating import doc_fill as df
    doc, found = _form(data)
    listed = "; ".join(label + (f" (holds {current[:80]})" if current else "")
                       for _f, label, current in found[:MAX_FIELDS_LISTED]) or "none"
    if len(found) > MAX_FIELDS_LISTED:
        listed = f"{len(found)} blanks (first {MAX_FIELDS_LISTED}): {listed}"
    if not wanted:
        raise Refused(f"Name the blanks to fill. The form's blanks: {listed}.")
    values: dict[str, str] = {}
    diff: list[dict[str, Any]] = []
    for label, value in wanted.items():
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise Refused(f"The value for \"{str(label)[:60]}\" is text or a number.")
        text = _words(str(value), "value", empty=False)
        key = df.normalize(label)
        hits = [f for f in found if df.normalize(f[1]) == key or f[0] == label]
        if len(hits) != 1:
            why = ("is not a blank of this form (a field that holds a value already is "
                   "changed with find and replace)") if not hits else \
                f"names {len(hits)} blanks"
            raise Refused(f"\"{str(label)[:60]}\" {why}. The form's blanks: {listed}.")
        fid, name, current = hits[0]
        if current:
            raise Refused(f"\"{name}\" already holds \"{current[:60]}\": to change it, find "
                          "and replace that text.")
        if fid in values:
            raise Refused(f"\"{name}\" is named twice.")
        values[fid] = text
        diff.append({"field": name, "before": "", "after": text})
    return doc.write(values), diff


# -- a redline of two Word documents

_TOKEN = re.compile(r"\s+|\d+(?:[.,]\d+)*|\w+|[^\w\s]")
_RPR = re.compile(r"<w:rPr>.*?</w:rPr>|<w:rPr/>", re.S)
_PPR = re.compile(r"<w:pPr>.*?</w:pPr>|<w:pPr/>", re.S)
MAX_REDLINE_LISTED = 500


def _main_part(z: zipfile.ZipFile) -> str:
    return next(p for p, k in _word_parts(z).items() if k == "main")


def _paragraphs(xml: str) -> list[tuple[re.Match[str], str]]:
    return [(p, "".join(unescape(r.group(2)) for r in _RUN_TEXT.finditer(p.group(0))))
            for p in _PARA.finditer(xml)]


class _Marks:
    def __init__(self) -> None:
        self.n = 7000

    def ins(self, runs: str) -> str:
        self.n += 1
        return f'<w:ins w:id="{self.n}" w:author="Workbench">{runs}</w:ins>'

    def dele(self, runs: str) -> str:
        self.n += 1
        runs = re.sub(r"<w:t(\s[^>]*)?>", lambda m: "<w:delText" + (m.group(1) or "") + ">",
                      runs).replace("</w:t>", "</w:delText>")
        return f'<w:del w:id="{self.n}" w:author="Workbench">{runs}</w:del>'


def _run(text: str, rpr: str) -> str:
    return f'<w:r>{rpr}<w:t xml:space="preserve">{escape(text, quote=False)}</w:t></w:r>'


def _rewritten(para: str, before: str, after: str, marks: _Marks) -> str:
    """The newer paragraph's XML with its words diffed against the older text: the words
    kept, deleted and inserted as runs in its own first run's formatting."""
    head = re.match(r"<w:p(\s[^>]*)?>", para)
    if head is None:
        return para
    ppr = _PPR.search(para)
    first = re.search(r"<w:r[ >].*?</w:r>", para, re.S)
    rpr = _RPR.search(first.group(0)).group(0) if first and _RPR.search(first.group(0)) else ""
    a, b = _TOKEN.findall(before), _TOKEN.findall(after)
    out = []
    import difflib
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op in ("replace", "delete"):
            out.append(marks.dele(_run("".join(a[i1:i2]), rpr)))
        if op in ("replace", "insert"):
            out.append(marks.ins(_run("".join(b[j1:j2]), rpr)))
        if op == "equal":
            out.append(_run("".join(b[j1:j2]), rpr))
    return f"{head.group(0)}{ppr.group(0) if ppr else ''}{''.join(out)}</w:p>"


def _all_runs(para: str, wrap: Any) -> str:
    """The paragraph with every run wrapped (inserted or deleted as a whole)."""
    return re.sub(r"<w:r[ >].*?</w:r>", lambda m: wrap(m.group(0)), para, flags=re.S)


def redline(old_name: str, old: bytes, new_name: str, new: bytes
            ) -> tuple[bytes, list[dict[str, Any]]]:
    """The newer Word document with its differences from the older one as tracked changes
    (module doc), and the list of what changed (``field`` paragraph n of the newer
    document, or "removed"; ``before``, ``after``)."""
    import difflib
    for name in (old_name, new_name):
        if kind_of(name)[0] != ".docx":
            raise Refused("A redline compares two Word documents (.docx).")
    with _open(old) as z:
        old_xml = z.read(_main_part(z)).decode("utf-8")
    with _open(new) as z:
        part = _main_part(z)
        new_xml = z.read(part).decode("utf-8")
    a, b = _paragraphs(old_xml), _paragraphs(new_xml)
    marks = _Marks()
    swap: dict[int, str] = {}          # newer paragraph index -> its XML
    before_at: dict[int, list[str]] = {}   # removed paragraphs, put before index n
    changed: list[dict[str, Any]] = []
    matcher = difflib.SequenceMatcher(None, [t.strip() for _, t in a],
                                      [t.strip() for _, t in b], autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            continue
        pairs = min(i2 - i1, j2 - j1) if op == "replace" else 0
        for k in range(pairs):
            swap[j1 + k] = _rewritten(b[j1 + k][0].group(0), a[i1 + k][1], b[j1 + k][1], marks)
            changed.append({"field": f"paragraph {j1 + k + 1}", "before": a[i1 + k][1],
                            "after": b[j1 + k][1]})
        for k in range(i1 + pairs, i2):
            gone = _all_runs(a[k][0].group(0), marks.dele)
            before_at.setdefault(j1 + pairs, []).append(gone)
            changed.append({"field": "removed", "before": a[k][1], "after": ""})
        for k in range(j1 + pairs, j2):
            swap[k] = _all_runs(b[k][0].group(0), marks.ins)
            changed.append({"field": f"paragraph {k + 1}", "before": "", "after": b[k][1]})
    if not changed:
        raise Refused("The two documents hold the same text: nothing to mark.")
    out, pos = [], 0
    for n, (para, _text) in enumerate(b):
        out.append(new_xml[pos:para.start()])
        out += before_at.get(n, [])
        out.append(swap.get(n, para.group(0)))
        pos = para.end()
    tail = new_xml[pos:]
    if before_at.get(len(b)):
        cut = tail.find("<w:sectPr")
        cut = cut if cut >= 0 else tail.find("</w:body>")
        tail = tail[:cut] + "".join(before_at[len(b)]) + tail[cut:]
    out.append(tail)
    return _rezip(new, {part: "".join(out).encode("utf-8")}), changed[:MAX_REDLINE_LISTED]
