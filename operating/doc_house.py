"""How a made document's parts become its model and its deck (``plx.make_document``):
the Markdown, the tables read from statements and the typed sheets read into one
``report_model`` book (the workbook, the report page and the deck all draw it), the
Word/PDF cover block, and a deck designed as slides. Split from ``instruct_files`` (its
size cap); the file kinds' own writers stay there. Evidence: isolated-fixture."""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from operating import instruct_files as files

def _clean_words(text: str) -> str:
    """Words as a file holds them: no card or secret, no doubt mark, no em dash."""
    from operating.doc_render import without_doubt_marks
    return files._XML_ILLEGAL_RE.sub("", files._no_em_dash(without_doubt_marks(files.mask_served(str(text)))))


def _md_parts(segment: str, cap: int, title: str = ""
              ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A Markdown stretch as (tables, notes): each table a section (its heading its title,
    the lines above it its note), every other line a note (a heading a bold note)."""
    from operating import doc_render as dr
    from operating import report_model as rm
    sections, notes = [], []
    for sec in files._split_xlsx_sections(segment, cap):
        if files._section_is_heading_only(sec):
            continue   # a heading with nothing under it holds nothing to show
        rows = [list(r) for r in sec["rows"]]
        first_multi = next((i for i, r in enumerate(rows) if len(r) >= 2), None)
        end = first_multi
        while end is not None and end < len(rows) and len(rows[end]) >= 2:
            end += 1
        if first_multi is not None and end == first_multi + 1:
            # one line of cells and no rows under it ("Total | 17,487.44"): a line of
            # the text, never a header of an empty table
            rows[first_multi] = [" ".join(str(c).strip() for c in rows[first_multi]
                                          if str(c).strip())]
            first_multi = None
        if not sec.get("has_table") or first_multi is None:
            for i, r in enumerate(rows):
                text = dr.strip_md(" ".join(str(c) for c in r if str(c).strip()))
                bullet = dr.BULLET.match(str(r[0]) if r else "")
                if bullet:
                    text = "\u2022 " + dr.strip_md(bullet.group(2))
                if text and text != title:   # the document's title heads the Read Me
                    notes.append({"text": text, "heading": bool(
                        i == 0 and sec.get("has_heading") and not bullet)})
            continue
        lead = [dr.strip_md(r[0]) for r in rows[:first_multi] if r and str(r[0]).strip()]
        lead = [x for x in lead if x != title or x == sec.get("name")]
        title = sec.get("name") or (lead[0] if lead else "")
        note_lines = [x for x in lead if x and x != title]
        tail = [dr.strip_md(r[0]) for r in rows[end:] if r and str(r[0]).strip()]
        header, body = rows[first_multi], rows[first_multi + 1:end]
        sections.append(rm.section_from_text(
            str(sec.get("name") or ""), str(title), " ".join(note_lines + tail),
            [dr.plain(str(h)).strip() for h in header], body, totals=True))
    return sections, notes


def _statement_section(t: Mapping[str, Any]) -> dict[str, Any]:
    """A table read from a statement as a section: typed by the database when its rows
    came with them (``table`` ``columns``/``rows``), else from its Markdown lines."""
    from operating import report_model as rm
    if t.get("columns") is not None and t.get("rows") is not None:
        clean_rows = [[_clean_words(v) if isinstance(v, str) else v for v in r]
                      for r in t["rows"]]
        sec = rm.section_from_statement({**t, "rows": clean_rows,
                                         "columns": [_clean_words(c) for c in t["columns"]]})
    else:
        lines = [ln for ln in str(t.get("lines") or "").split("\n") if ln.strip()]
        cells = [files._parse_pipe_row(_clean_words(ln)) for ln in lines]
        sec = rm.section_from_text("", "", "", cells[0] if cells else [], cells[1:],
                                   totals=True)
    sec["title"] = _clean_words(t.get("title") or "")
    if t.get("partial"):
        sec["note"] = (str(sec.get("note") or "") + " " + files.PARTIAL_NOTE).strip()
    return sec


def book(content: str, charts: Sequence[Mapping[str, Any]] = (), cap: int = files.MAX_ROWS,
         tables: Sequence[Mapping[str, Any]] = (),
         citations: Sequence[Mapping[str, Any]] = (),
         structured_sheets: Sequence[Mapping[str, Any]] = (), *, title: str = "",
         figures: Sequence[Mapping[str, Any]] = (), summary: Sequence[Any] = (),
         next_steps: Sequence[Any] = (), placed: Any = None) -> dict[str, Any]:
    """The document's ``report_model`` (one model for the workbook and the report page):
    its Markdown split into tables and notes in order, each "[table N]" read from its
    statement where it stands (the rest after), the structured sheets, the charts, the key
    figures and the sources. ``content`` is the person's words (masked here); ``tables``
    and ``charts`` are already masked of their statements (``make``). ``placed``
    (``file_measure.Placement``) is told each table placed with its rows."""
    from operating import doc_render as dr
    from operating import report_model as rm
    content = _clean_words(content)
    lines = content.split("\n")
    head = next((ln for ln in lines if ln.strip()), "")
    if not title and re.match(r"^#\s+\S", head.strip()):
        title = dr.strip_md(head)   # the first heading titles the workbook (and the table under it)
    sections: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    used: set[int] = set()
    buf: list[str] = []

    def flush() -> None:
        if buf:
            got, said = _md_parts("\n".join(buf), cap, title)
            sections.extend(got)
            notes.extend(said)
            buf.clear()

    for ln in lines:
        at = files._TABLE_AT.match(ln)
        if at:
            n = int(at.group(1)) - 1
            if n < len(tables) and n not in used:
                # a heading right above it is its title (never two)
                heading = None
                said = [x for x in buf if x.strip()]
                if said and files._HEADING_LINE.match(said[-1]):
                    heading = dr.strip_md(said[-1])
                    buf.remove(said[-1])
                flush()
                used.add(n)
                sec = _statement_section(tables[n])
                if placed is not None:
                    placed.table(n, len(sec.get("rows") or ()))
                if heading and not sec["title"]:
                    sec["title"] = heading
                elif heading:
                    sec["name"] = heading
                sections.append(sec)
            continue
        if files._CHART_AT.match(ln):
            continue
        buf.append(ln)
    flush()
    for n, t in enumerate(tables):
        if n not in used:
            sections.append(_statement_section(t))
            if placed is not None:
                placed.table(n, len(sections[-1].get("rows") or ()))
    sources = [{"item": r[0], "records": r[1], "as_of": r[2], "measure": r[3],
                "statement": r[4]} for r in files._sources_rows(tables, charts, citations)[1:]]
    return rm.build(title=title, content_sections=sections, notes=notes,
                    sheets=structured_sheets, figures=figures, charts=charts,
                    sources=sources, summary=summary, next_steps=next_steps,
                    clean=_clean_words)


def _xlsx(content: str, charts: Sequence[Mapping[str, Any]] = (), cap: int = files.MAX_ROWS,
          tables: Sequence[Mapping[str, Any]] = (),
          citations: Sequence[Mapping[str, Any]] = (),
          structured_sheets: Sequence[Mapping[str, Any]] = (), *, title: str = "",
          figures: Sequence[Mapping[str, Any]] = (), summary: Sequence[Any] = (),
          next_steps: Sequence[Any] = (), placed: Any = None) -> bytes:
    """The house-style workbook (``xlsx_house``) of the document's model (``book``);
    ``placed`` as ``book`` and ``xlsx_house.workbook`` tell it."""
    from operating import xlsx_house
    return xlsx_house.workbook(book(content, charts, cap, tables, citations,
                                    structured_sheets, title=title, figures=figures,
                                    summary=summary, next_steps=next_steps, placed=placed),
                               placed)


def _drawn_only(chart: Mapping[str, Any]) -> dict[str, Any]:
    """A category chart (bar, pie, funnel; no panels) without the categories that hold no
    value in any series, saying how many it leaves out; any other chart as it is."""
    out = dict(chart)
    if chart.get("kind") not in ("bar", "pie", "donut", "funnel") or chart.get("panels"):
        return out
    series = list(chart.get("series") or ())
    keep = [i for i in range(len(chart.get("labels") or ()))
            if any(i < len(s.get("values") or ()) and s["values"][i] is not None for s in series)]
    gone = len(chart.get("labels") or ()) - len(keep)
    if not gone:
        return out
    out["labels"] = [chart["labels"][i] for i in keep]
    out["series"] = [{**s, "values": [s["values"][i] for i in keep]} for s in series]
    out["skipped"] = int(chart.get("skipped") or 0) or gone
    return out


SLIDE_TABLE_FONT = 1400   # a table shown on a slide of its own is read at 14 pt
SLIDE_TABLE_MOST = 6      # ... and has at most this many rows; a longer one is summed up on
#                           its slide and goes whole in the appendix


def _deck(bk: Mapping[str, Any], placed: Any = None) -> bytes:
    """A deck designed as slides from the document's model (``book``): a title slide, the
    key figures large (titled with the writer's message), a slide per chart (its title the
    message), a table on its own slide only when it is short enough to read at 14 pt
    (otherwise its count and totals on a slide and the whole table in the appendix, every
    row), what to do next, the appendix and the sources (statements in speaker notes).
    ``placed``: each chart drawn or not (``chart_docs.pptx``)."""
    from operating import chart_docs
    from operating import report_model as rm
    title = str(bk.get("title") or "")
    summary = list(bk.get("summary") or ())
    as_of = rm.shown(bk.get("as_of"), {"type": "date"}) if bk.get("as_of") else ""
    slides: list[dict[str, Any]] = [{"layout": "title", "title": title, "lines": [
        *([f"Data as of {as_of}"] if as_of else [])]}]
    figs = [{"label": f["label"],
             "note": (f"= {f['basis']}" if f.get("basis") else f.get("note") or ""),
             "shown": (f"{f['currency']} " if f.get("currency") else "")
             + rm.shown(f.get("value"), {"type": f["type"]})}
            for f in bk.get("figures") or ()]
    if figs:
        stated = [f for f in bk.get("figures") or () if not f.get("basis")]
        slides.append({"layout": "figures", "title": summary[0] if summary else "Key figures",
                       "figures": figs, "lines": [*summary[1:2], *(
                           ["Figures without an = line are as the answer states them; the "
                            "others are the file's own tables."] if stated else summary[2:3])]})
    elif len(summary) > 1:
        slides.append({"title": summary[0], "lines": summary[1:3]})
    for n, chart in enumerate(bk.get("charts") or ()):   # in the order make was given them
        slides.append({"title": str(chart.get("title") or ""), "lines": [],
                       "chart": _drawn_only(chart), "chart_n": n})
    appendix: list[dict[str, Any]] = []
    overview: list[str] = []
    for sec in bk.get("sections") or ():
        cols, rows = list(sec.get("columns") or ()), list(sec.get("rows") or ())
        if not rows:
            continue
        name = str(sec.get("title") or sec.get("name") or "")
        header = [rm.text_of(c.get("name")) for c in cols]
        body = [[rm.shown(r[c] if c < len(r) else None, col) for c, col in enumerate(cols)]
                for r in rows]
        right = [c.get("type") in rm.NUMERIC for c in cols]
        widths = [max(3, min(40, max(len(x) for x in [h, *(r[c] for r in body)])))
                  for c, h in enumerate(header)]
        src = next((x for x in bk.get("sources") or () if x.get("item") == name), None)
        said_where = []
        if src:
            n_rec = rm.text_of(src.get("records"))
            said_where.append(f"Source: {n_rec} {'record' if n_rec == '1' else 'records'}"
                              + (f", as of {src['as_of']}" if src.get("as_of") else "") + ".")
            if src.get("measure"):
                said_where.append(f"Measure: {src['measure']}.")
            if src.get("statement"):
                said_where.append("Statement: " + str(src["statement"]))
        if len(rows) <= SLIDE_TABLE_MOST and len(cols) <= SLIDE_TABLE_MOST:
            slides.append({"title": name, "lines": [], "notes": said_where, "table": {
                "header": header, "rows": body, "right": right, "widths": widths,
                "font": SLIDE_TABLE_FONT}})
            continue
        # too long to read on a slide: named on the overview slide (rows and totals), every
        # row and column in the appendix
        totals = sec.get("totals") or {}
        count = f"{len(rows):,} {'row' if len(rows) == 1 else 'rows'}"
        sums = "; ".join(f"{header[int(k)]} " + (f"{cols[int(k)]['currency']} "
                                                  if cols[int(k)].get("currency") else "")
                         + rm.shown(v, cols[int(k)]) for k, v in totals.items())
        overview.append(f"- {name}: {count}" + (f"; total {sums}" if sums else ""))
        # every row and column: at most 7 columns a slide (the first, the row's key, on
        # each), the rest on the slides after
        groups = [list(range(len(cols)))] if len(cols) <= 7 else \
            [[0, *range(i, min(i + 6, len(cols)))] for i in range(1, len(cols), 6)]
        for g, colset in enumerate(groups):
            for start in range(0, len(body), files.SLIDE_TABLE_ROWS):
                part = f" (columns {colset[1] + 1}-{colset[-1] + 1})" if len(groups) > 1 else ""
                appendix.append({
                    "title": f"Appendix: {name}{part}" + (" (continued)" if start else ""),
                    "lines": [], "notes": said_where, "table": {
                        "header": [header[c] for c in colset],
                        "rows": [[r[c] for c in colset] for r in body[start:start + files.SLIDE_TABLE_ROWS]],
                        "right": [right[c] for c in colset], "widths": [widths[c] for c in colset]}})
    if overview:
        slides.append({"title": "The tables behind these figures", "lines": [
            *overview, "Every row and column is in the appendix."]})
    steps = list(bk.get("next_steps") or ())
    if steps:
        slides.append({"title": "What to do next", "lines": [f"- {t}" for t in steps]})
    notes = [str(n.get("text") or "") for n in bk.get("notes") or () if n.get("text")]
    for start in range(0, len(notes), 6):
        appendix.append({"title": "Notes" + (" (continued)" if start else ""),
                         "lines": [f"- {t}" for t in notes[start:start + 6]]})
    srcs = list(bk.get("sources") or ())
    src_lines = [f"{x.get('item')}: {rm.text_of(x.get('records'))} rows"
                 + (f", as of {x.get('as_of')}" if x.get("as_of") else "") for x in srcs]
    src_notes = [f"{x.get('item')}: Statement: {x.get('statement')}" for x in srcs
                 if x.get("statement")]
    for start in range(0, len(src_lines), 10):   # every source, ten a slide
        appendix.append({"title": "Sources" + (" (continued)" if start else ""),
                         "lines": src_lines[start:start + 10],
                         "notes": src_notes if not start else []})
    slides += appendix
    raw = chart_docs.pptx(slides, placed)
    return files._polish_pptx_bytes(raw, max(len(slides), 1))


def _with_cover(content: str, title: str, figures: Sequence[Mapping[str, Any]],
                summary: Sequence[Any]) -> str:
    """A Word or PDF document opening with its cover block: the title, what it finds (the
    writer's summary lines, at most 3) and the key figures, then the sections."""
    from operating import report_model as rm
    if not (summary or figures):
        return content
    lines = content.split("\n")
    at = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    head: list[str] = []
    if at is not None and re.match(r"^#\s+\S", lines[at].strip()):
        head, lines = lines[:at + 1], lines[at + 1:]
    elif title:
        head = [f"# {title}"]
    cover = [rm.text_of(x).strip() for x in summary if rm.text_of(x).strip()][:3]
    figs = [f for f in figures if isinstance(f, Mapping) and f.get("label")]
    cell = lambda t: str(t).replace("|", "/").replace("\n", " ")   # a cell never splits

    def block(heading: str, rows: list[Mapping[str, Any]], basis: bool) -> list[str]:
        out = ["", f"| {heading} | Value | {'Where it comes from' if basis else 'Note'} |",
               "|---|---|---|"]
        for f in rows:
            v = rm.shown(f.get("value"), {"type": f["type"]})
            unit = f" {f['currency']}" if f.get("currency") else ""
            last = f["basis"] if basis else (f.get("note") or "")
            out.append(f"| {cell(f['label'])} | {cell(v + unit)} | {cell(last)} |")
        return out
    checked = [f for f in figs if f.get("basis")]
    stated = [f for f in figs if not f.get("basis")]
    if checked:
        cover += block("Key figure", checked, True)
    if stated:   # not found in the document's tables: as the answer states them
        cover += block("From the answer", stated, False)
    return "\n".join(head + cover + [""] + lines)


def cleaned_inputs(sheets: Sequence[Any], figures: Sequence[Any], clean_text: Any
                   ) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]]]:
    """The typed sheets and key figures a document was given, their words cleaned as the
    document's words are (``clean_text(text, limit)``: the people exclusion and secrets) and
    their types kept (a number stays a number); and the cell cleaner itself."""
    def cell(value: Any) -> Any:
        if isinstance(value, str):
            return clean_text(value, 2000)
        if isinstance(value, Mapping):
            return {k: (clean_text(v, 2000) if isinstance(v, str) else v)
                    for k, v in value.items() if k in ("text", "url")}
        if value is None or isinstance(value, (int, float)):
            return value
        return clean_text(str(value), 2000)

    out = []
    for sh in sheets:
        if not isinstance(sh, Mapping):
            continue
        one = {"name": clean_text(sh.get("name"), 120), "title": clean_text(sh.get("title"), 300),
               "subtitle": clean_text(sh.get("subtitle"), 500),
               "headers": [clean_text(h, 200) for h in (sh.get("headers") or ())],
               "rows": [[cell(c) for c in r] for r in (sh.get("rows") or ())
                        if isinstance(r, (list, tuple))],
               "totals": bool(sh.get("totals", True))}
        if isinstance(sh.get("columns"), list):
            one["columns"] = [{k: (clean_text(v, 200) if isinstance(v, str) else v)
                               for k, v in c.items()
                               if k in ("name", "type", "currency", "currency_column", "total")}
                              for c in sh["columns"] if isinstance(c, Mapping)]
        out.append(one)
    figs = [{k: (cell(v) if k != "of" else {a: cell(b) for a, b in v.items()
                                             if a in ("table", "column", "how")})
             for k, v in f.items() if k in ("label", "value", "type", "currency", "note")
             or (k == "of" and isinstance(v, Mapping))}
            for f in figures if isinstance(f, Mapping)]
    return cell, out, figs
