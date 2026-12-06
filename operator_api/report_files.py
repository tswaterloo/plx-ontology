"""The files of a page the model designed (``report_page``): the one filled page drawn as
each kind a person asks for (the A4 PDF of the page, the Word file of the page as laid out,
the deck of its slides, the workbook with every bound table whole). Evidence:
isolated-fixture."""
from __future__ import annotations

import re
from typing import Any, Mapping

from operator_api import report_layout as rl
from operating import report_model as rm

KINDS = ("docx", "pdf", "pptx", "xlsx")


def _source_row(s: Mapping[str, Any]) -> dict[str, str]:
    """A source as the report model's Sources rows hold it (words only)."""
    return {"item": rl.source_words(s), "records": str(s.get("records") or ""),
            "as_of": str(s.get("as_of") or ""), "measure": str(s.get("measure") or ""),
            "statement": str(s.get("statement") or "")}


def _native(chart: Mapping[str, Any]) -> dict[str, Any]:
    """A page's chart as Office draws it natively (Word, Excel): a waterfall without its
    computed total (Office adds the running total itself)."""
    out = {k: v for k, v in chart.items() if k != "total"}
    if chart.get("total"):
        out["total_label"] = rm.text_of(chart["total"].get("label"))
    out["x"] = ""   # the page's words name the chart; no column name on its axis
    out["sourced_elsewhere"] = True
    one = len(chart.get("series") or ()) == 1
    out["series"] = [{"name": (s.get("currency") or "") if one else s.get("name"),
                      "values": s.get("values")} for s in chart.get("series") or ()]
    out.setdefault("spec", {})
    return out


def _cell(text: Any) -> str:
    return rm.text_of(text).replace("|", "/").replace("\n", " ").strip()


def _table(columns: list[Mapping[str, Any]], rows: list[list[Any]],
           totals: Mapping[str, Any]) -> list[str]:
    """A bound table as the Word writer's Markdown rows: every row, its totals last."""
    from operating import report_html as rh
    head = [_cell(rh._head(c)) for c in columns]
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for r in rows:
        out.append("| " + " | ".join(_cell(rm.shown(r[c] if c < len(r) else None, col))
                                     for c, col in enumerate(columns)) + " |")
    if totals and len(rows) > 1:
        at = next((c for c in range(len(columns)) if str(c) not in totals), None)
        out.append("| " + " | ".join(
            _cell(rm.shown(totals[str(c)], col)) if str(c) in totals
            else ("Total" if c == at else "") for c, col in enumerate(columns)) + " |")
    return out


# ------------------------------------------------------------------------------ designed pages

STALE_HOURS = 24


def page_doc(kept: Mapping[str, Any], theme: str = "light", now: Any = None) -> str:
    """The kept page with its theme set (its own CSS draws light and dark); shown more than
    a day after its data, it says so at its top (never passed off as today's)."""
    import datetime as dt
    import html as _html
    doc = str(kept.get("page") or "")
    # the house's own rules (the embedded font, a long table's switch, small screens) as
    # they are now: the page's first style block is ours, the model's follows it
    from operating import report_html
    from operator_api import report_page
    doc = re.sub(r"<style>.*?</style>", lambda m: "<style>" + report_page.BASE_CSS
                 % report_html._font() + "</style>", doc, count=1, flags=re.S)
    theme = "dark" if theme == "dark" else "light"
    doc = doc.replace('data-theme="light"', f'data-theme="{theme}"', 1)
    if now is not None and kept.get("as_of") and \
            now - rl._instant(kept["as_of"]) > dt.timedelta(hours=STALE_HOURS):
        said = _html.escape(f"These figures are as they stood on {rl.when(kept['as_of'])}. "
                            "Ask again for today's.")
        doc = doc.replace("<body", "<body", 1)
        at = doc.index(">", doc.index("<body")) + 1
        doc = doc[:at] + f'<p class="plx-asof plx-screen">{said}</p>' + doc[at:]
    return doc


def page_book(kept: Mapping[str, Any]) -> dict[str, Any]:
    """A designed page's tables whole and its charts as a ``report_model`` book."""
    sections = []
    for b in kept.get("tables") or ():
        whole = b.get("full") or b
        sections.append({"name": rm.text_of(b.get("title") or "Table")[:31],
                         "title": rm.text_of(b.get("title") or ""),
                         "note": rm.text_of(b.get("totals_note")),
                         "columns": list(whole["columns"]), "rows": list(whole["rows"]),
                         "totals": dict(whole.get("totals") or {}), "totals_note": ""})
    heads = [t for k, t in kept.get("outline") or () if k in ("h1", "p")][:2]
    return {"version": rm.VERSION, "title": rm.text_of(kept.get("title")), "subtitle": "",
            "as_of": kept.get("as_of"), "figures": [], "notes": [], "summary": heads[1:2],
            "next_steps": [], "sections": sections,
            "charts": [_native(c) for c in kept.get("charts") or ()],
            "sources": [_source_row(s) for s in kept.get("sources") or ()]}


def page_docx(kept: Mapping[str, Any]) -> bytes:
    """A plain Word file of the page's reading order: headings, paragraphs, its tables
    (every row) and native charts."""
    from operating import instruct_files as files
    lines: list[str] = []
    charts: list[dict[str, Any]] = []
    tables = list(kept.get("tables") or ())
    all_charts = list(kept.get("charts") or ())
    for kind, what in kept.get("outline") or ():
        if kind in ("h1", "h2", "h3", "h4"):
            lines += ["", "#" * min(int(kind[1]), 3) + " " + _cell(what)]
        elif kind == "li":
            lines.append("- " + _cell(what))
        elif kind == "p":
            lines += ["", _cell(what)]
        elif kind == "table" and what < len(tables):
            b = tables[what]
            lines += [""] + _table(list(b["columns"]), list(b["rows"]), b.get("totals") or {})
            if b.get("totals_note"):
                lines.append("*" + _cell(b["totals_note"]) + "*")
        elif kind == "chart" and what < len(all_charts):
            charts.append(_native(all_charts[what]))
            lines += ["", f"[chart {len(charts)}]"]
    srcs = list(dict.fromkeys(rl.source_words(s) for s in kept.get("sources") or ()))
    if srcs:
        lines += ["", "*Sources: " + _cell("; ".join(srcs)) + "*"]
    if kept.get("as_of"):
        lines.insert(0, f"*Data as of {rl.when(kept['as_of'])}*")
    return files._docx("\n".join(lines).strip(), charts)


def page_deck(kept: Mapping[str, Any]) -> bytes:
    """The model's slides drawn as pictures, one a slide (exactly as designed), each with
    its words as the picture's alternative text and in the speaker notes."""
    from operating import chart_docs, report_pdf
    deck = kept.get("deck")
    if not isinstance(deck, Mapping) or not deck.get("doc"):
        raise ValueError("this report has no slides")
    from operator_api import report_page
    images = report_pdf.pngs(report_pdf.html_pdf(report_page.concrete(deck["doc"], "light")))
    words = list(deck.get("text") or ())
    out = []
    for i, png in enumerate(images):
        said = words[i] if i < len(words) else ""
        out.append({"items": [{"kind": "picture", "x": 0, "y": 0, "w": chart_docs.SLIDE_W,
                               "h": chart_docs.SLIDE_H, "png": png, "alt": said}],
                    "notes": [said] if said else []})
    return chart_docs.pptx(out)


def make_page(kind: str, kept: Mapping[str, Any]) -> bytes:
    """A designed page as the file of ``kind``."""
    if kind == "pdf":
        from operating import report_pdf
        from operator_api import report_page
        doc = report_page.concrete(page_doc(kept, "light"), "light")
        over = report_pdf.overflow(doc) if report_pdf._weasy() is not None else []
        if over:
            raise report_pdf.PdfRefused("pdf_overflow", "; ".join(over[:10]))
        return report_pdf.html_pdf(doc)
    if kind == "pptx":
        return page_deck(kept)
    if kind == "docx":
        # the page as it prints, written as Word (WeasyPrint lays it out); without the
        # engine, its reading order as a plain Word file (said in the log)
        from operating import html_docx, report_pdf
        from operator_api import report_page
        if report_pdf._weasy() is not None:
            return html_docx.docx(report_page.concrete(page_doc(kept, "light"), "light"))
        import logging
        logging.getLogger("operator_api.report_files").warning(
            "designed page as Word without WeasyPrint: its reading order only")
        return page_docx(kept)
    if kind == "xlsx":
        from operating import xlsx_house
        return xlsx_house.workbook(page_book(kept))
    raise ValueError(f"a report is made as {', '.join(KINDS)}")
