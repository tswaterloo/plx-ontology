"""The customer's quotation for the app's Quotes page finish: the same page the Ask makes
with ``plx.make_document`` (purpose quote), designed by the model over the draft's own
results (``quote_api.quote_results``: header, lines, taxes, totals) in the company's own
quotation layout, and filled, checked and printed by the same code
(``AssistantToolsMixin._page_document_call``: every figure a reference to the draft, the
letterhead the company's own, the PDF printed from the kept page).

``design(backend, reader, draft)``: one model turn with no tools (``humanize.rewriter`` on the
operator's login, the Ask's model) writes the page; a page the check refuses goes back to
the model with every problem named, ``TRIES`` times at most, and then the finish says why
no document was made (never a page from a fixed template, never a silent blank). The layout
the model follows is read from the company's own sent quotations (``doc_style`` templates:
the fixed words of its newest quotation layout by position; another customer's values are
never given). The words it may type are only what the draft's results hold (an address
line, a code); what no record holds is named by the header's ``not_in_records`` and left
out.

Evidence label: ``isolated-fixture`` (``operator_api/tests/test_quote_api.py``, a scripted
writer); live-unverified until the Quotes page live check runs.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Mapping, Optional

LOG = logging.getLogger("operator_api.quote_design")
TRIES = 3            # model turns per finish: a page still refused after them is said, not made
SECONDS = 900.0      # one turn's wall clock (a hung call), said when reached

ROLE = (
    "You design one customer quotation as a single HTML page for a PDF, following the "
    "company's own quotation layout given below, with the page rules given below. You "
    "write only the page: no words before or after it, no Markdown fence.")


def company_layout(state_dir: Any) -> list[str]:
    """The company's newest quotation layout as its own sent quotations print it (the house
    layout, ``doc_layout.house``, the same ``report_page.letterhead_lines`` reads): one line
    per row, its fixed words by column, a value's place as ``[value]`` (never another
    customer's value). Empty: none on record."""
    from . import doc_layout
    best = doc_layout.house(state_dir, "quote")
    return doc_layout.rows(best.get("units") or ()) if best else []


def _prompt(view: Mapping[str, Any], layout: list[str], problems: list[str],
            letterhead: bool, last: str = "", heading: str = "") -> str:
    parts = [{k: r.get(k) for k in ("part", "result", "about", "columns", "rows")}
             for r in view.get("results") or ()]
    lines = [
        "THE DRAFT'S RESULTS (bind every figure and field to them by id; a cell's reference "
        "is {{<result>#row=N.<column>}}; an amount is written {{...|money}}):",
        json.dumps(parts, default=str, ensure_ascii=False),
        "",
        heading or "THE COMPANY'S OWN QUOTATION LAYOUT (its newest sent quotation, top to "
        "bottom; [value] is where a value goes):" if layout else
        "No quotation the company sent is on record: design the quotation yourself from "
        "the draft's results.",
        *layout,
        "",
        "Rules for this quotation: "
        + ("put <div data-plx-letterhead></div> where the letterhead goes (the company's "
           "own, filled by the host); " if letterhead else
           "no letterhead of the company's own is on record: leave the letterhead out "
           "(never write the company's address from memory); ")
        + "print {{today}} as the quotation date; every amount is in the currency its own "
        "result row states (bind the currency column and print it on the page); print each tier's lines, taxes and totals (one block per tier "
        "when there are several); a field no record holds (the header's not_in_records) is "
        "left out, never written from memory. Every digit on the page is a reference or "
        "text a result holds: no page number (the PDF has its own pages), no number the "
        "layout shows as a sample (its 0.00, its page 1). Nothing may run wider than the "
        "A4 page: let long cells wrap.",
    ]
    if problems:
        lines += ["", "YOUR LAST PAGE (below) WAS REFUSED. Keep its design and fix each of "
                  "these problems (every problem every earlier try had too):", *problems,
                  "", "YOUR LAST PAGE:", last]
    return "\n".join(lines)


def _page_rules() -> str:
    from .assistant_tools import DOCUMENT_SPEC
    return str(DOCUMENT_SPEC["description"])


def writer_for() -> Callable[[str], Optional[str]]:
    """One model turn, no tools, the Ask's model on the operator's login."""
    from operating import humanize
    from .simple_ask import settings
    model, effort = settings()
    return humanize.rewriter(model=model, effort=effort, seconds=SECONDS,
                             feature="quote_design", caller="operator_api.quote_design",
                             system_prompt=ROLE + "\n\nPAGE RULES:\n" + _page_rules())


def _html(reply: str) -> str:
    text = reply.strip()
    fenced = re.match(r"^```[a-zA-Z]*\n(.*)\n```$", text, re.S)
    return fenced.group(1) if fenced else text


def design(backend: Any, reader: Any, draft: Mapping[str, Any], *,
           writer: Optional[Callable[[str], Optional[str]]] = None) -> dict[str, Any]:
    """The customer's quotation page and its PDF for ``draft``: ``{"made": True, file_id,
    name, kind, size, download_url, page_url, pdf_url}``, or ``{"made": False, "why"}``."""
    from . import ask_refs, report_pages
    from .quote_api import view
    got = view(draft)
    if not got.get("results"):
        return {"made": False, "why": got.get("lines_why") or "The draft has no priced lines."}
    guard_of = getattr(backend, "_instruct_guard", None)
    guard = guard_of() if callable(guard_of) else None
    page_call = getattr(backend, "_page_document_call", None)
    if guard is None or not callable(page_call):
        return {"made": False, "why": "The document maker is paused on this server, so no "
                                      "quotation was made; nothing else changed."}
    events = [{"type": "tool_call", "name": ask_refs.QUOTE_TOOL,
               "input": {"action": "get", "id": draft.get("id")},
               "result": json.dumps(got, default=str)}]
    from .report_page import letterhead_lines
    from . import doc_layout
    layout = company_layout(getattr(backend, "state_dir", None))
    # the layout the person chose for this customer's quotations, or for all of theirs
    # (``doc_layout.remembered``), else the house layout
    customer = str((draft.get("customer") or {}).get("name") or "")
    chosen = doc_layout.remembered(getattr(backend, "memory", None), reader, "quote",
                                   customer) or []
    layout_from, heading, fallback = doc_layout.HOUSE, "", ""
    if chosen and chosen[0]["layout_from"] != doc_layout.HOUSE:
        try:
            ref = doc_layout.reference(backend, reader, chosen[0]["layout_from"])
            layout_from, layout = chosen[0]["layout_from"], ref["rows"]
            heading = ("THE LAYOUT THEY CHOSE FOR THESE QUOTATIONS (top to bottom; [value] "
                       "is where a value goes, never its value):")
        except doc_layout.Unopened as why:
            LOG.warning("chosen quote layout not read (%s): the house layout is used",
                        why.code)
            fallback = ("The layout they chose for these quotations can't be read now ("
                        + str(why) + "), so the company's house layout was used.")
    from . import company_logo
    has_letterhead = bool(letterhead_lines(getattr(backend, "state_dir", None))) \
        or company_logo.load(getattr(backend, "state_dir", None)) is not None
    write = writer or writer_for()
    name = f"Quotation {(draft.get('customer') or {}).get('name') or ''}".strip()
    problems: list[str] = []
    last = ""
    for turn in range(1, TRIES + 1):
        reply = write(_prompt(got, layout, problems, has_letterhead, last, heading))
        if not reply or not reply.strip():
            LOG.warning("quote design turn %d: no reply", turn)
            return {"made": False, "why": "The page designer did not answer, so no quotation "
                                          "was made; finish again to retry."}
        last = _html(reply)
        made = page_call(reader, {"page": last, "purpose": "quote", "name": name,
                                  "layout_from": layout_from,
                                  ask_refs.SESSION_RESULTS: events}, "pdf", guard)
        if isinstance(made, Mapping) and made.get("file_id"):
            out = {"made": True, **{k: made.get(k) for k in (
                "file_id", "name", "kind", "size", "download_url")}}
            out.update(report_pages.urls(str(made["file_id"]), {}))
            note = " ".join(x for x in (str(made.get("made_as") or ""), fallback) if x)
            if note:
                out["note"] = note
            return out
        why = str((made or {}).get("refused") or "the page was not made")
        LOG.warning("quote design turn %d refused: %s", turn, why[:500])
        problems.append(f"try {turn}: {why}")
    return {"made": False, "why": f"The quotation page was refused {TRIES} times "
                                  f"({problems[-1]}); nothing was made: finish again, or "
                                  "make it in Ask."}


__all__ = ["SECONDS", "TRIES", "company_layout", "design", "writer_for"]
