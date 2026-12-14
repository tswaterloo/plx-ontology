"""The layout a document the model designs follows (``plx.make_document`` ``layout_from``):
the company's own house layout, or any document the person points to, read for its layout
and never for its values; and the layout a person chose, remembered for next time.

* **The house layout** (``house``): of a kind (quote, letter, ...), the company's newest
  PDF layout of that kind it sent three or more times, as the sent-documents miner learned
  it (``operating.doc_style``: fixed words by position, a value's place without its value).
  The letterhead (``report_page.letterhead_lines``) and the Quotes page's designer
  (``quote_design``) read it here; the file (tens of MB) is parsed once per version.
* **Any document as the layout** (``reference``): a ``file:`` (the person's own upload or
  made file), ``sharepoint://`` or mail-attachment handle, opened through the same door
  as ``plx.read_document`` (``doc_read_tool._open``: the reader's own access, then the
  people exclusion over its whole text). It is read as units by position
  (``doc_style.read``); each unit's role comes from the company's learned layout the
  document belongs to (a member, the exemplar, or the one its fixed words match best,
  ``doc_style.SIMILAR`` or more): fixed words are given as written, a value's place as
  ``[value]``. A document that matches no learned layout gives its words, and
  each unit that holds a value (``doc_style.values_in``: money, a date, a quantity, a
  number, an identifier, an address, an email) as ``[value]``. With the rows: the page
  size, the fonts it names, where its pictures sit (and whether one is the company's own
  logo), and its tables' headers.
* **Never another customer's values** (``copied``): a page made ``layout_from`` a
  document is refused when its own typed words (outside references) carry a value unit of
  that document that no result of this answer holds; the numbers on it are bound to the
  records by the page check as always.
* **Remembered** (``remember``, ``remembered``): the person's choice, kept in their own
  memory as a preference (``memory.Memory.remember``, every check of memory applies) of
  subject ``document_layout|<purpose>|<customer>`` (empty customer: their choice for any),
  citing the document; a later choice for the same purpose and customer supersedes it.
  Read back for the model when it asks for the house layout, and always in the person's
  core memory.

Evidence: isolated-fixture (``operator_api/tests/test_report_layout.py``)."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import threading
import zipfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence
from xml.etree import ElementTree as ET

LOG = logging.getLogger("operator_api.doc_layout")
HOUSE = "house"
MIN_SENT = 3          # a house layout is one the company sent repeatedly (three or more)
SUBJECT = "document_layout"
_LOCK = threading.Lock()
_KEPT: dict[str, tuple[Any, ...]] = {}


# ---- the company's learned layouts ---------------------------------------------------------

def _path(state_dir: Any) -> Path:
    return Path(str(state_dir or "")) / "doc-style" / "templates.json"


def _load(state_dir: Any) -> tuple[list[dict[str, Any]], dict[int, frozenset[str]]]:
    """The learned layouts and each one's fixed-words fingerprint, parsed once per version
    of the file. None on record: []; unreadable: logged, []."""
    from operating import doc_style as ds
    path = _path(state_dir)
    try:
        st = path.stat()
    except FileNotFoundError:
        return [], {}
    except OSError as err:
        LOG.warning("learned layouts not read: %s", type(err).__name__)
        return [], {}
    stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
    with _LOCK:
        kept = _KEPT.get(str(path))
    if kept is not None and kept[0] == stamp:
        return kept[1], kept[2]
    try:
        got = json.loads(path.read_text("utf-8"))
        templates = [t for t in got.get("templates") or () if isinstance(t, dict)]
    except (OSError, ValueError, AttributeError) as err:
        LOG.warning("learned layouts not read: %s", type(err).__name__)
        return [], {}
    prints = {i: frozenset(s for s in (ds.shape(str(u.get("text") or ""))
                                       for u in t.get("units") or ()
                                       if isinstance(u, dict) and u.get("role") == "fixed")
                           if ds._wordy(s) and len(s) <= 160)
              for i, t in enumerate(templates)}
    with _LOCK:
        _KEPT[str(path)] = (stamp, templates, prints)
    return templates, prints


def house(state_dir: Any, kind: str = "quote") -> Optional[dict[str, Any]]:
    """The company's house layout of ``kind`` (module doc); None when none is on record."""
    templates = _load(state_dir)[0]
    sent = [t for t in templates if t.get("kind") == kind and t.get("format") == "pdf"
            and len(t.get("members") or ()) >= MIN_SENT]
    if not sent:
        return None
    return max(sent, key=lambda t: str((t.get("exemplar") or {}).get("sent") or ""))


def rows(units: Iterable[Mapping[str, Any]]) -> list[str]:
    """A layout's units top to bottom: one line per row, its cells by column, a fixed
    unit's words as written and a value's place as ``[value]`` (what it is reads from the
    fixed words around it)."""
    by_row: dict[int, dict[int, str]] = {}
    for u in units:
        row, col = u.get("row"), u.get("col")
        if not isinstance(row, int) or not isinstance(col, int):
            continue
        text = str(u.get("text") or "").strip() if u.get("role") == "fixed" else "[value]"
        cells = by_row.setdefault(row, {})
        cells[col] = f"{cells[col]} {text}" if col in cells else text
    return [f"row {r}: " + " | ".join(by_row[r][c] for c in sorted(by_row[r]))
            for r in sorted(by_row)]


# ---- a document as the layout ---------------------------------------------------------------

class Unopened(Exception):
    """The reference is not read: ``result`` is the error the model gets."""

    def __init__(self, result: Mapping[str, Any]) -> None:
        said = result.get("error") if isinstance(result.get("error"), Mapping) else {}
        self.code, self.message = str(said.get("code") or ""), str(said.get("message") or "")
        super().__init__(self.message or self.code)
        self.result = dict(result)


def _opened(backend: Any, reader: Any, handle: str, *, text: bool = True
            ) -> tuple[str, bytes]:
    """(name, bytes) of the reference through ``plx.read_document``'s door, its whole text
    screened by the people exclusion; Unopened with why otherwise. ``text=False``: the
    bytes only, never decoded to text (a file to be looked at: a picture has none)."""
    from operating import doc_read
    from . import doc_read_tool as drt
    try:
        guard = backend._instruct_guard()
    except Exception:  # noqa: BLE001 - undecidable: nothing read, said
        guard = None
    if guard is None or getattr(guard, "unavailable", "absent"):
        raise Unopened(drt._error("not_ready", "Documents can't be read right now: the list "
                                  "of people whose data stays out is not loaded."))
    got = drt._open(backend, reader, handle)
    if isinstance(got, dict):
        raise Unopened(got)
    name, data = got
    if name.endswith(drt.CAPTURED_SUFFIX):
        raise Unopened(drt._error("not_readable", "Only the text of that document is kept "
                                  "here, not its original: its layout can't be read. Use "
                                  "another document, the house layout, or ask for the file."))
    if not text:
        return name, data
    try:
        doc_read.read(name, data, ocr=False)
    except doc_read.Unread as why:
        raise Unopened(drt._error("unreadable", str(why))) from None
    return name, data


def _belongs(templates: Sequence[tuple[Mapping[str, Any], frozenset[str]]], handle: str,
             digest: str, units: Sequence[Any], fmt: str
             ) -> tuple[Optional[Mapping[str, Any]], str]:
    """The learned layout the document is one of (a member or the exemplar), else the one
    whose fixed words it shares most (``SIMILAR`` or more), with how; (None, "") for none."""
    from operating import doc_style as ds
    for t, _print in templates:
        ex = t.get("exemplar") or {}
        sources = [str(ex.get("source") or "")] + [
            str(m.get("source") or "") for m in t.get("members") or () if isinstance(m, dict)]
        if ex.get("digest") == digest or handle in sources \
                or any(s.endswith(f"sha256={digest}") for s in sources):
            return t, "sent"
    mine = ds.fingerprint(units)
    best, score = None, ds.SIMILAR
    for t, fixed in templates:
        if t.get("format") != fmt or not fixed:
            continue
        s = ds.similarity(mine, fixed)
        if s >= score:
            best, score = t, s
    return best, ("like" if best is not None else "")


def _roles(units: Sequence[Any], template: Optional[Mapping[str, Any]]
           ) -> list[dict[str, Any]]:
    """Each unit with its role (module doc): by the learned layout's unit at the same place
    when the document is one of a learned layout, else by the values it holds; ``row`` is
    its line in reading order (a PDF's line on its page, a table's or sheet's row, a
    paragraph), ``col`` its cell on that line."""
    from operating import doc_style as ds
    by_uid = {str(u.get("uid")): u for u in (template or {}).get("units") or ()
              if isinstance(u, dict) and u.get("uid")}
    lines: dict[str, int] = {}
    out = []
    for u in units:
        if template is not None:
            t = by_uid.get(u.uid) or {}
            fixed = t.get("role") == "fixed" and ds.squash(t.get("text")) == ds.squash(u.text)
        else:
            fixed = not ds.values_in(u.text)
        key = u.uid.rsplit(":", 1)[0] if u.uid.startswith("pdf:") else \
            f"{u.block}|{u.row}" if u.row >= 0 else u.uid
        out.append({"row": lines.setdefault(key, len(lines)), "col": max(u.col, 0),
                    "role": "fixed" if fixed else "variable", "text": u.text})
    return out


def _look(data: bytes, fmt: str, logo_sha: Optional[str]) -> dict[str, Any]:
    """Its page size, the fonts it names and where its pictures sit, as far as the file
    says them; what is not read is said (``not_read``), never guessed."""
    try:
        if fmt == "pdf":
            return _look_pdf(data)
        return _look_office(data, fmt, logo_sha)
    except Exception as err:  # noqa: BLE001 - said in the result, never a guess
        LOG.info("layout look not read: %s", type(err).__name__)
        return {"not_read": f"its page, fonts and pictures ({type(err).__name__})"}


def _look_pdf(data: bytes) -> dict[str, Any]:
    # the one PDF reader's structural walk (document_understanding.open_pdf / pdf_page_text)
    from integrations import document_understanding as du
    pdf, failure = du.open_pdf(data)
    if pdf is None:
        raise ValueError(f"pdf_not_opened:{failure}")
    fonts: list[str] = []
    pictures: list[dict[str, Any]] = []
    first = pdf.pages[0]
    width, height = float(first.mediabox.width), float(first.mediabox.height)
    for n, page in enumerate(pdf.pages, 1):
        res = page.get("/Resources") or {}
        for f in (res.get("/Font") or {}).values():
            name = str(f.get_object().get("/BaseFont") or "").lstrip("/").split("+")[-1]
            if name and name not in fonts:
                fonts.append(name)
        xobj = {str(k): v.get_object() for k, v in (res.get("/XObject") or {}).items()}

        def placed(op: bytes, args: Any, cm: Any, _tm: Any, n: int = n,
                   xobj: Mapping[str, Any] = xobj) -> None:
            if op == b"Do" and args and str(xobj.get(str(args[0]), {}).get("/Subtype")) \
                    == "/Image":
                a, _b, _c, d, e, f = (float(x) for x in cm)
                pictures.append({"page": n, "left_mm": _mm(e), "top_mm": _mm(height - f - d),
                                 "width_mm": _mm(a), "height_mm": _mm(d)})
        du.pdf_page_text(page, operand_visitor=placed)
    return {"page_mm": [_mm(width), _mm(height)], "fonts": fonts, "pictures": pictures}


def _mm(points: float) -> float:
    return round(points * 25.4 / 72, 1)


_EMU_MM = 36000
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_XDR = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"


def _look_office(data: bytes, fmt: str, logo_sha: Optional[str]) -> dict[str, Any]:
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    fonts: list[str] = []
    pictures: list[dict[str, Any]] = []
    out: dict[str, Any] = {}

    def add_font(name: Optional[str]) -> None:
        if name and not name.startswith("+") and name not in fonts:
            fonts.append(name)

    def rels(part: str) -> dict[str, str]:
        folder, _, leaf = part.rpartition("/")
        path = f"{folder}/_rels/{leaf}.rels"
        if path not in names:
            return {}
        return {r.get("Id"): f"{folder}/{r.get('Target')}".replace(f"{folder}/../", "")
                for r in ET.fromstring(z.read(path))}

    def media_sha(part: str, rid: Optional[str]) -> Optional[str]:
        target = rels(part).get(rid or "")
        return hashlib.sha256(z.read(target)).hexdigest() if target in names else None

    if fmt == "docx":
        for theme in (n for n in names if n.startswith("word/theme/")):
            for el in ET.fromstring(z.read(theme)).iter(_A + "latin"):
                add_font(el.get("typeface"))
        for part in [n for n in names if re.fullmatch(r"word/(document|styles|header\d*|"
                                                      r"footer\d*)\.xml", n)]:
            root = ET.fromstring(z.read(part))
            for el in root.iter(_W + "rFonts"):
                add_font(el.get(_W + "ascii"))
            if part == "word/document.xml":
                size = next(root.iter(_W + "pgSz"), None)
                if size is not None and size.get(_W + "w"):
                    out["page_mm"] = [round(int(size.get(_W + "w")) / 56.69, 1),
                                      round(int(size.get(_W + "h") or 0) / 56.69, 1)]
            where = part.split("/")[-1].split(".")[0].rstrip("0123456789")
            for drawing in [*root.iter(_WP + "inline"), *root.iter(_WP + "anchor")]:
                ext = drawing.find(_WP + "extent")
                embeds = [e.get(_R + "embed") for e in drawing.iter() if e.get(_R + "embed")]
                align = drawing.find(f"{_WP}positionH/{_WP}align")
                pic = {"part": where, "width_mm": round(int(ext.get("cx")) / _EMU_MM, 1)
                       if ext is not None else None,
                       "height_mm": round(int(ext.get("cy")) / _EMU_MM, 1)
                       if ext is not None else None}
                if align is not None and align.text:
                    pic["align"] = align.text
                if logo_sha and logo_sha in (media_sha(part, e) for e in embeds):
                    pic["company_logo"] = True
                pictures.append(pic)
    else:   # xlsx
        if "xl/styles.xml" in names:
            for el in ET.fromstring(z.read("xl/styles.xml")).iter():
                if el.tag.endswith("}name") and el.get("val"):
                    add_font(el.get("val"))
        for part in (n for n in names if re.fullmatch(r"xl/drawings/drawing\d+\.xml", n)):
            for anchor in ET.fromstring(z.read(part)):
                at = anchor.find(_XDR + "from")
                embeds = [e.get(_R + "embed") for e in anchor.iter() if e.get(_R + "embed")]
                if at is None or not embeds:
                    continue
                pic = {"from_cell": {"col": int(at.findtext(_XDR + "col") or 0),
                                     "row": int(at.findtext(_XDR + "row") or 0)}}
                if logo_sha and logo_sha in (media_sha(part, e) for e in embeds):
                    pic["company_logo"] = True
                pictures.append(pic)
    return {**out, "fonts": fonts, "pictures": pictures}


def reference(backend: Any, reader: Any, handle: str) -> dict[str, Any]:
    """The reference's layout for the model (module doc) and, under ``_guarded``, the text
    of each of its value units (for ``copied``) and under ``name`` its file name (which may
    name its own customer): neither is given to the model. Unopened when it can't be read."""
    from operating import doc_style as ds
    from . import company_logo
    name, data = _opened(backend, reader, handle)
    try:
        reading = ds.read(data)
    except ds.StyleRefused as why:
        from . import doc_read_tool as drt
        raise Unopened(drt._error("no_layout", f"Its layout can't be read ({why.code}): a "
                                  "layout is read from a PDF, Word or Excel file.")) from None
    digest = hashlib.sha256(data).hexdigest()
    templates, prints = _load(getattr(backend, "state_dir", None))
    ok = _author_ok(backend)
    template, how = _belongs([(t, prints.get(i, frozenset())) for i, t in enumerate(templates)
                              if ok(t)], handle, digest, reading.units, reading.format)
    units = _roles(reading.units, template)
    if template is not None and not any(u["role"] == "fixed" for u in units):
        # a layout learned from one customer's documents fixes none of its words (fixed
        # text spans two parties): its values are told by what they hold instead
        template, how = None, "one_party"
        units = _roles(reading.units, None)
    logo = company_logo.load(getattr(backend, "state_dir", None))
    look = _look(data, reading.format, (logo or {}).get("sha256"))
    tables = [{"header": [c["header"] for c in t.get("columns") or ()]}
              for t in ds.tables_of(reading.units) if t.get("columns")]
    hidden = [u["text"] for u in units if u["role"] != "fixed"]
    # what the reference holds as a value may not be typed on the page; the company's own
    # wording in this layout and in its house layout of the kind is no one's value
    same = house(getattr(backend, "state_dir", None), str((template or {}).get("kind") or ""))
    wording = {ds.squash(u.get("text")) for t in (template, same) if t
               for u in t.get("units") or () if u.get("role") == "fixed"}
    guarded = [t for t in hidden if ds.squash(t) not in wording]
    out = {"layout_from": handle, "name": name, "format": reading.format,
           "roles": {"sent": "the company's learned layout this document was sent in: its "
                             "fixed words as written, each value's place as [value]",
                     "like": "the company's learned layout whose fixed words it shares: "
                             "its fixed words as written, each value's place as [value]",
                     "one_party": "the company's learned layout of it was sent to one "
                                  "customer only, so it fixes no words: its words, each unit "
                                  "holding a value as [value]",
                     "": "no learned layout of the company matches it: its words, each "
                         "unit holding a value as [value]"}[how],
           "rows": rows(units), "tables": tables, **look, "values_hidden": len(hidden),
           "_guarded": guarded}
    return out


def _author_ok(backend: Any) -> Any:
    """Whether a learned layout may be used: never one of an author the people exclusion
    keeps out (``AssistantToolsMixin._learned_author_ok``)."""
    ok = getattr(backend, "_learned_author_ok", None)
    guard = backend._instruct_guard()
    return (lambda t: bool(ok(t, guard))) if callable(ok) else (lambda t: True)


def held(events: Sequence[Mapping[str, Any]]) -> str:
    """Every cell of this answer's record results (not a document's rows: a reference read
    as a table holds that document's own values), squashed into one text."""
    from operating import doc_style as ds
    from . import ask_refs
    cells = []
    for rid, res in ask_refs.results(events).items():
        if rid.startswith("doc://"):
            continue
        for row in res.rows.values():
            cells += [ds.squash(str(c)) for c in row if c is not None]
    return "\n".join(cells)


def copied(page: str, guarded: Sequence[str], events: Sequence[Mapping[str, Any]]
           ) -> list[str]:
    """Each value of the reference typed in the page's own words that no record result of
    this answer holds (module doc), as a page problem."""
    from operating import doc_style as ds
    from . import ask_refs
    from . import report_page as rp
    root = rp.parse(page)
    words = [rp._said(root)] + [v for n in root.walk() for k, v in n.attrs
                                if k in rp.TEXT_ATTRS and v]
    typed = ds.squash(ask_refs._REF.sub(" ", " ".join(words)))
    have = held(events)
    out = []
    for text in dict.fromkeys(ds.squash(g) for g in guarded):
        if not ds._wordy(text) or text in have:
            continue
        if ds._names_in(typed, [text]):
            out.append(f"{text!r} is the reference document's own value (its customer's, "
                       "not this one's), typed on the page: a value comes from this "
                       "answer's records, bound as a reference, or is left out")
    return out


# ---- the person's choice ---------------------------------------------------------------------

def _subject(purpose: str, customer: str = "") -> str:
    from operating import doc_style as ds
    return f"{SUBJECT}|{purpose}|{ds.squash(customer)}"


def remember(store: Any, reader: Any, *, purpose: str, customer: str, handle: str,
             name: str) -> Optional[int]:
    """Keep the person's layout choice (module doc); its item id, or None when memory may
    not keep it (said by the caller)."""
    if store is None:
        return None
    whom = f" to {customer}" if customer else ""
    what = "the company's house layout" if handle == HOUSE else f"the layout of {name}"
    text = (f"For {purpose}s{whom}, they chose {what} (plx.make_document layout_from "
            f"{handle}).")
    cites = [] if handle == HOUSE else [{"handle": handle, "label": name}]
    try:
        return store.remember(reader, kind="preference", text=text, source="ask",
                              subject=_subject(purpose, customer), citations=cites)
    except Exception as err:  # noqa: BLE001 - the made file stands; "not kept" is said
        LOG.warning("layout choice not kept: %s", type(err).__name__)
        return None


def remembered(store: Any, reader: Any, purpose: str, customer: str = ""
               ) -> Optional[list[dict[str, Any]]]:
    """The person's kept layout choices for ``purpose``: for this customer first, then for
    any; each ``{"for", "layout_from", "said"}``. None when their memory can't be read
    (logged; the caller says so), [] when none is kept or memory is not set up."""
    if store is None:
        return []
    want = [_subject(purpose, customer)] if customer else []
    want.append(_subject(purpose))
    try:
        items = store.items(reader, kinds=("preference",), limit=None)
    except Exception as err:  # noqa: BLE001 - said by the caller, never read as "none"
        LOG.warning("remembered layouts not read: %s", type(err).__name__)
        return None
    got = {str(i.get("subject")): i for i in items
           if str(i.get("subject") or "").startswith(f"{SUBJECT}|{purpose}|")}
    out = []
    for subject in dict.fromkeys(want):
        item = got.get(subject)
        if item is None:
            continue
        cites = [c.get("handle") for c in item.get("citations") or () if c.get("handle")]
        out.append({"for": subject.split("|", 2)[2] or "any customer",
                    "layout_from": cites[0] if cites else HOUSE, "said": item.get("text")})
    return out


__all__ = ["HOUSE", "Unopened", "copied", "held", "house", "reference", "remember",
           "remembered", "rows"]
